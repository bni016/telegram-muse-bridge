#!/usr/bin/env python3
"""Telegram <-> personal-agent file-queue bridge daemon.

Architecture:
  user -> bot daemon -> queue/requests/<uuid>.json
  5s hook claims atomically (noclobber, max 2 workers, 300s lease)
    and wakes an agent worker only when a request exists
  worker -> queue/replies/<uuid>.json (atomic rename)
  daemon polls replies/outbound every 500ms, delivers, cleans up;
  a 15s sweeper clears orphan thinking indicators and writes heartbeat.
Token comes from TELEGRAM_BOT_TOKEN or config.json (gitignored).
Idle cost is zero agent tokens: no AI API is called by this daemon.
"""
import fcntl, json, os, re, sys, threading, time, urllib.error, urllib.request, uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BRIDGE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("BRIDGE_CONFIG", BRIDGE / "config.json"))
DEFAULTS = {
    "allowed_user_ids": [], "allowed_chat_ids": [],
    "bot_token": "", "queue_dir": "./queue",
    "system_prompt": "You are a personal assistant. Reply helpfully.",
    "instant_replies": {}, "history_limit": 4, "history_char_cap": 600,
    "thinking_text": "thinking...", "rich_rtl": False,
    "timezone": "UTC", "attachment_root": ".",
    "max_download_mb": 20, "max_upload_mb": 50,
    "bot_commands": [
        {"command": "start", "description": "Start"},
        {"command": "help", "description": "Help"},
        {"command": "status", "description": "Bridge status"},
        {"command": "quota", "description": "Quota"},
        {"command": "logs", "description": "Bridge logs"},
        {"command": "cancel", "description": "Cancel queue"},
        {"command": "rich", "description": "Render text as Rich"},
        {"command": "vpn", "description": "Fresh VPN configs"},
        {"command": "proxy", "description": "Fresh Telegram proxies"},
        {"command": "tor", "description": "Fresh Tor bridges"}],
    "quota_instruction": "Report the live quota/usage you can verify, as a clean Rich table. Never invent numbers; say plainly what is unavailable. Reply as {\"text\": \"...\", \"rich\": true}.",
    "channel_post_chat_ids": [],
    "enable_fresh_commands": True,
}
def load_config(path=CONFIG_PATH):
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(Path(path).read_text(encoding="utf-8")))
    except Exception:
        pass
    cfg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("bot_token") or ""
    return cfg
CFG = load_config()
QUEUE = Path(CFG["queue_dir"])
if not QUEUE.is_absolute():
    QUEUE = BRIDGE / QUEUE
for d in ("requests", "replies", "claims", "outbound", "failed", "media"):
    (QUEUE / d).mkdir(parents=True, exist_ok=True)
STATE = BRIDGE / "state.json"
HISTORY = BRIDGE / "history.jsonl"
THINKING = BRIDGE / "thinking.json"
ALLOW_USERS = set(CFG["allowed_user_ids"])
ALLOW_CHATS = set(CFG["allowed_chat_ids"])
SYSTEM_PROMPT = CFG["system_prompt"]
INSTANT = CFG.get("instant_replies") or {}
lock = threading.RLock()
attempts = {}
ATTACHMENT_ROOT = Path(CFG["attachment_root"]).expanduser()
if not ATTACHMENT_ROOT.is_absolute():
    ATTACHMENT_ROOT = (BRIDGE / ATTACHMENT_ROOT).resolve()
TOKEN = CFG["bot_token"]

def log(msg):
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def api(method, payload=None, timeout=35, multipart=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    if multipart:
        data, ctype = multipart
        req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype})
    else:
        data = json.dumps(payload or {}).encode()
        req = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"ok": False, "description": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "description": str(e)[:200]}


def atomic_write(path, obj):
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat()


def _chunk_text(text, limit=3900, rich=False):
    """Split on line boundaries so links/configs are never cut in half.

    Rich mode treats fenced code blocks and markdown tables as atomic
    blocks: a fence is never split, and an over-limit table splits only
    between rows with its header repeated in the next chunk."""
    if not rich:
        chunks, current = [], ""
        for line in text.splitlines():
            while len(line) > limit:
                if current:
                    chunks.append(current); current = ""
                chunks.append(line[:limit]); line = line[limit:]
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > limit and current:
                chunks.append(current); current = line
            else:
                current = candidate
        if current or not chunks:
            chunks.append(current)
        return chunks
    blocks, lines, i = [], text.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            block = [line]; i += 1
            while i < len(lines):
                block.append(lines[i]); i += 1
                if block[-1].strip().startswith("```"):
                    break
            blocks.append(block)
        elif line.lstrip().startswith("|"):
            block = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                block.append(lines[i]); i += 1
            blocks.append(block)
        else:
            blocks.append([line]); i += 1
    chunks, current = [], ""
    def flush():
        nonlocal current
        if current:
            chunks.append(current); current = ""
    for block in blocks:
        piece = "\n".join(block)
        if len(piece) > limit and block[0].lstrip().startswith("|") \
                and len(block) > 2:
            header = "\n".join(block[:2])
            for row in block[2:]:
                candidate = f"{current}\n{row}" if current else f"{header}\n{row}"
                if len(candidate) > limit and current not in ("", header):
                    flush(); current = f"{header}\n{row}"
                else:
                    current = candidate
            continue
        if len(piece) > limit:  # oversized fence/line: hard-split as last resort
            flush()
            for j in range(0, len(piece), limit):
                chunks.append(piece[j:j + limit])
            continue
        candidate = f"{current}\n{piece}" if current else piece
        if len(candidate) > limit and current:
            flush(); current = piece
        else:
            current = candidate
    flush()
    return chunks or [""]


def rich_buttons_markup(buttons):
    """In-text Rich buttons (<tg-button> rows) appended to Rich markdown."""
    rows = []
    for row in buttons or []:
        cells = []
        for b in row:
            style = b.get("style", "primary")
            if b.get("url"):
                cells.append(f'<tg-button style="{style}" url="{b["url"]}">{b["text"]}</tg-button>')
            elif b.get("copy_text"):
                cells.append(f'<tg-button style="{style}" copy-text="{b["copy_text"]}">{b["text"]}</tg-button>')
            else:
                data = b.get("callback_data", b["text"])
                cells.append(f'<tg-button style="{style}" callback-data="{data}">{b["text"]}</tg-button>')
        rows.append("<tg-button-row>" + "".join(cells) + "</tg-button-row>")
    return "\n".join(rows)


def send_text(chat_id, text, thread=None, reply_to=None, rich=False, buttons=None,
              rich_buttons=None):
    text = (text or "").strip() or "…"
    use_rich = bool((rich or rich_buttons) and not buttons)
    if use_rich and rich_buttons:
        text = text + "\n\n" + rich_buttons_markup(rich_buttons)
    chunks = _chunk_text(text, rich=use_rich)
    last = None
    for idx, chunk in enumerate(chunks):
        payload = {"chat_id": chat_id, "text": chunk,
                   "link_preview_options": {"is_disabled": True}}
        if thread: payload["message_thread_id"] = thread
        if reply_to: payload["reply_parameters"] = {"message_id": reply_to}
        if buttons and idx == len(chunks) - 1: payload["reply_markup"] = {"inline_keyboard": buttons}
        if use_rich:
            rich_payload = {"chat_id": chat_id,
                    **({"message_thread_id": thread} if thread else {}),
                    "rich_message": {"markdown": chunk, "is_rtl": bool(CFG.get("rich_rtl"))}}
            if reply_to and idx == 0:
                rich_payload["reply_parameters"] = {"message_id": reply_to}
            r = api("sendRichMessage", rich_payload)
            if r.get("ok"):
                last = r; continue
            # plain fallback for this chunk only
        last = api("sendMessage", payload)
        if not last.get("ok") and reply_to:
            payload.pop("reply_parameters", None)
            last = api("sendMessage", payload)
    return last


def send_file(chat_id, kind, file_path, caption=None, thread=None, caption_parse_mode=None):
    p = Path(file_path).expanduser()
    try:
        p.resolve().relative_to(ATTACHMENT_ROOT.resolve())
    except Exception:
        return {"ok": False, "description": "attachment outside attachment_root blocked"}
    if not p.is_file():
        return {"ok": False, "description": "file not found"}
    if p.stat().st_size > CFG["max_upload_mb"] * 1024 * 1024:
        return {"ok": False, "description": "file over upload limit"}
    method = {"photo": "sendPhoto", "video": "sendVideo", "voice": "sendVoice",
              "audio": "sendAudio", "animation": "sendAnimation",
              "sticker": "sendSticker", "video_note": "sendVideoNote"}.get(kind, "sendDocument")
    field = {"photo": "photo", "video": "video", "voice": "voice",
             "audio": "audio", "animation": "animation",
             "sticker": "sticker", "video_note": "video_note"}.get(kind, "document")
    boundary = uuid.uuid4().hex
    parts = []
    def add(name, value):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f"name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    add("chat_id", str(chat_id))
    if thread: add("message_thread_id", str(thread))
    if caption: add("caption", caption[:1024])
    if caption and caption_parse_mode: add("parse_mode", caption_parse_mode)
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
                 f"filename=\"{p.name}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode())
    prefix = b"".join(parts); suffix = f"\r\n--{boundary}--\r\n".encode()
    class Stream:
        def __init__(self): self.f = open(p, "rb"); self.stage = 0
        def __len__(self): return len(prefix) + p.stat().st_size + len(suffix)
        def read(self, n=-1):
            if self.stage == 0:
                self.stage = 1; return prefix
            if self.stage == 1:
                chunk = self.f.read(65536)
                if chunk: return chunk
                self.f.close(); self.stage = 2
            if self.stage == 2:
                self.stage = 3; return suffix
            return b""
    return api(method, timeout=300,
               multipart=(Stream(), f"multipart/form-data; boundary={boundary}"))



def do_action(chat_id, thread, req, act):
    """All Telegram output types worker can request via reply/outbound actions."""
    t = act.get("type")
    base = {"chat_id": act.get("chat_id") or chat_id}
    if thread and t not in ("reaction", "edit", "delete", "pin", "unpin"):
        base["message_thread_id"] = thread
    if t in ("photo","video","voice","audio","document","animation","sticker","video_note"):
        if act.get("file_id"):
            m = {"photo":"sendPhoto","video":"sendVideo","voice":"sendVoice","audio":"sendAudio",
                 "document":"sendDocument","animation":"sendAnimation","sticker":"sendSticker",
                 "video_note":"sendVideoNote"}[t]
            return api(m, {**base, t: act["file_id"], "caption": act.get("caption","")})
        return send_file(base["chat_id"], t, act.get("file_path",""), act.get("caption"), thread, act.get("caption_parse_mode"))
    if t == "text":
        return send_text(base["chat_id"], act.get("text",""), thread,
                         act.get("reply_to"), rich=bool(act.get("rich")),
                         buttons=act.get("buttons"),
                         rich_buttons=act.get("rich_buttons"))
    if t == "location":
        return api("sendLocation", {**base, "latitude": act["latitude"], "longitude": act["longitude"]})
    if t == "venue":
        return api("sendVenue", {**base, "latitude": act["latitude"], "longitude": act["longitude"],
                                 "title": act.get("title",""), "address": act.get("address","")})
    if t == "contact":
        return api("sendContact", {**base, "phone_number": act["phone_number"],
                                   "first_name": act.get("first_name",""),
                                   "last_name": act.get("last_name","")})
    if t == "poll":
        return api("sendPoll", {**base, "question": act["question"], "options": act["options"],
                                "is_anonymous": act.get("is_anonymous", False),
                                "allows_multiple_answers": act.get("allows_multiple_answers", False)})
    if t == "dice":
        return api("sendDice", {**base, "emoji": act.get("emoji", "🎲")})
    if t == "reaction":
        mid = act.get("message_id") or req.get("message_id")
        return api("setMessageReaction", {"chat_id": base["chat_id"], "message_id": mid,
                   "reaction": [{"type": "emoji", "emoji": act.get("emoji","👍")}]})
    if t == "edit":
        return api("editMessageText", {"chat_id": base["chat_id"],
                   "message_id": act["message_id"], "text": act.get("text","")})
    if t == "edit_caption":
        return api("editMessageCaption", {"chat_id": base["chat_id"],
                   "message_id": act["message_id"], "caption": act.get("caption",""),
                   **({"caption_entities": act["caption_entities"]} if act.get("caption_entities") else {})})
    if t == "delete":
        return api("deleteMessage", {"chat_id": base["chat_id"], "message_id": act["message_id"]})
    if t == "copy":
        return api("copyMessage", {**base, "from_chat_id": act.get("from_chat_id") or chat_id,
                                   "message_id": act["message_id"]})
    if t == "forward":
        return api("forwardMessage", {**base, "from_chat_id": act.get("from_chat_id") or chat_id,
                                      "message_id": act["message_id"]})
    if t == "pin":
        return api("pinChatMessage", {"chat_id": base["chat_id"], "message_id": act["message_id"]})
    if t == "unpin":
        return api("unpinChatMessage", {"chat_id": base["chat_id"], "message_id": act.get("message_id")})
    if t == "chat_action":
        return api("sendChatAction", {**base, "action": act.get("action","typing")})
    return {"ok": False, "description": f"unknown action {t}"}

def thinking_map():
    return load_json(THINKING, {})


def set_thinking(rid, chat_id, msg_id, thread=None):
    with lock:
        m = thinking_map(); m[rid] = {"chat_id": chat_id, "message_id": msg_id,
                                      "thread": thread}
        atomic_write(THINKING, m)

def send_thinking(rid, chat_id, thread=None):
    # One shared Thinking... per chat+thread; reuse if already shown.
    with lock:
        for info in thinking_map().values():
            if info.get("chat_id") == chat_id and info.get("thread") == thread:
                set_thinking(rid, chat_id, info["message_id"], thread)
                return
    r = send_text(chat_id, CFG["thinking_text"], thread)
    if r and r.get("ok"):
        set_thinking(rid, chat_id, r["result"]["message_id"], thread)


def clear_thinking(rid):
    with lock:
        m = thinking_map(); info = m.pop(rid, None)
        shared = info and any(v.get("message_id") == info.get("message_id")
                              and v.get("chat_id") == info.get("chat_id")
                              for v in m.values())
        atomic_write(THINKING, m)
    if info and not shared:
        api("deleteMessage", {"chat_id": info["chat_id"],
                              "message_id": info["message_id"]}, timeout=15)


def history_tail(n=None, chat_id=None, thread=None):
    try:
        out = []
        for x in HISTORY.read_text(encoding="utf-8").splitlines():
            if not x.strip(): continue
            e = json.loads(x)
            if chat_id is not None and e.get("chat_id") not in (None, chat_id): continue
            if thread is not None and e.get("thread") not in (None, thread): continue
            out.append({"role": e.get("role"), "text": e.get("text")})
        return out[-(n or CFG["history_limit"]):]
    except Exception:
        return []


def history_add(role, text, chat_id=None, thread=None):
    try:
        with open(HISTORY, "a", encoding="utf-8") as f:
            f.write(json.dumps({"role": role, "text": (text or "")[:CFG["history_char_cap"]],
                                "chat_id": chat_id, "thread": thread},
                               ensure_ascii=False) + "\n")
    except Exception:
        pass


def download_media(msg, rid):
    """Download first attachment <=20MB to queue/media; return info or None."""
    kinds = [("photo", None), ("document", None), ("voice", None), ("audio", None),
             ("video", None), ("animation", None), ("sticker", None),
             ("video_note", None)]
    for kind, _ in kinds:
        obj = msg.get(kind)
        if not obj:
            continue
        if kind == "photo":
            obj = obj[-1]
        fid, size = obj.get("file_id"), obj.get("file_size") or 0
        if not fid or size > CFG["max_download_mb"] * 1024 * 1024:
            return {"kind": kind, "file_id": fid, "too_big": size > CFG["max_download_mb"] * 1024 * 1024}
        r = api("getFile", {"file_id": fid}, timeout=20)
        if not r.get("ok"):
            return {"kind": kind, "file_id": fid, "error": r.get("description")}
        fp = r["result"]["file_path"]
        ext = Path(fp).suffix or ".bin"
        dest = QUEUE / "media" / f"{rid}{ext}"
        url = f"https://api.telegram.org/file/bot{TOKEN}/{fp}"
        try:
            with urllib.request.urlopen(url, timeout=60) as resp, open(dest, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk: break
                    f.write(chunk)
            return {"kind": kind, "file_id": fid, "path": str(dest)}
        except Exception as e:
            return {"kind": kind, "file_id": fid, "error": str(e)[:150]}
    return None


def cancel_all(chat_id, thread=None):
    n = 0
    for req in (QUEUE / "requests").glob("*.json"):
        try:
            data = load_json(req, {})
        except Exception:
            data = {}
        if data.get("chat_id") != chat_id:
            continue
        if thread and data.get("message_thread_id") != thread:
            continue
        rid = req.stem
        req.unlink(missing_ok=True)
        (QUEUE / "replies" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        clear_thinking(rid)
        n += 1
    return n



# --- /proxy + /vpn: fresh fetch on every tap, no cache, no loops -----
# Fresh on every tap: no cache, no background refreshers, so the
# bridge carries no extra pressure between commands.

_PROXY_SOURCES = (
    "https://raw.githubusercontent.com/0xRadikal/Free-Telegram-Proxy/main/stable/proxies.json",
    "https://raw.githubusercontent.com/0xRadikal/Free-Telegram-Proxy/main/fast/proxies.json",
)
_CONFIG_FAST_URL = ("https://raw.githubusercontent.com/0xRadikal/"
                    "Free-v2ray-Configs/main/fast/configs.txt")
_CONFIG_VERIFIED_URL = ("https://raw.githubusercontent.com/0xRadikal/"
                        "Free-v2ray-Configs/main/verified/configs.txt")
_CONFIG_SUB_URL = ("https://raw.githubusercontent.com/0xRadikal/"
                   "Free-v2ray-Configs/main/verified/configs_base64.txt")
_CONFIG_SCHEMES = ("vless://", "vmess://", "trojan://", "ss://",
                   "ssr://", "hysteria2://", "hy2://", "tuic://",
                   "wireguard://", "wg://")
_FETCH_TIMEOUT = 15
_FETCH_MAX_BYTES = 8 * 1024 * 1024


def _fetch_fresh(url, accept):
    """One fresh GET, no caching. requests if present (the egress proxy
    intermittently truncates large urllib bodies), urllib otherwise."""
    headers = {"User-Agent": "muse-telegram-bridge/1.0", "Accept": accept}
    try:
        import requests
    except Exception:
        requests = None
    if requests is not None:
        with requests.get(url, headers=headers, timeout=_FETCH_TIMEOUT,
                          allow_redirects=False, stream=True) as resp:
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            body = b""
            for part in resp.iter_content(65536):
                body += part
                if len(body) > _FETCH_MAX_BYTES:
                    raise ValueError("source too large")
            return body.decode("utf-8", "replace")
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT) as resp:
        if getattr(resp, "status", 200) != 200:
            raise ValueError(f"HTTP {resp.status}")
        body = resp.read(_FETCH_MAX_BYTES + 1)
    if len(body) > _FETCH_MAX_BYTES:
        raise ValueError("source too large")
    return body.decode("utf-8", "replace")


def _local_now():
    return datetime.now(ZoneInfo(CFG.get("timezone") or "UTC")).strftime("%Y-%m-%d %H:%M")


def _proxy_clean_rows(rows):
    clean, seen_ips = [], set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        server = str(row.get("server") or "").strip()
        secret = str(row.get("secret") or "").strip()
        try:
            port = int(row.get("port")); rtt = float(row.get("rtt_ms"))
            uptime = float(row.get("uptime")); checks = int(row.get("checks") or 0)
        except (TypeError, ValueError):
            continue
        ip = str(row.get("ip") or server).strip()
        if not re.fullmatch(r"[A-Za-z0-9.-]+", server):
            continue
        if not re.fullmatch(r"[0-9a-fA-F]+", secret):
            continue
        if not (1 <= port <= 65535 and 0 < rtt < 10000
                and 0 <= uptime <= 1 and checks >= 0):
            continue
        if ip in seen_ips:
            continue
        seen_ips.add(ip)
        clean.append({"server": server, "port": port, "secret": secret,
                      "ip": ip, "country": str(row.get("country") or "??")[:2],
                      "asn": row.get("asn"), "rtt_ms": rtt,
                      "uptime": uptime, "checks": checks})
    return clean


def _proxy_pick(rows, key, limit=8, exclude=None):
    picked, asn_counts = [], {}
    for row in sorted(rows, key=key):
        ident = (row["server"], row["port"], row["secret"])
        if exclude and ident in exclude:
            continue
        asn = row.get("asn")
        if asn is not None and asn_counts.get(asn, 0) >= 2:
            continue
        picked.append(row)
        if asn is not None:
            asn_counts[asn] = asn_counts.get(asn, 0) + 1
        if len(picked) >= limit:
            break
    return picked


def proxy_text():
    """Fresh MTProto list; raises if sources give too little."""
    merged, errors = {}, 0
    for url in _PROXY_SOURCES:
        try:
            rows = json.loads(_fetch_fresh(url, "application/json"))
            for row in _proxy_clean_rows(rows):
                ident = (row["server"], row["port"], row["secret"])
                old = merged.get(ident)
                if old is None or (row["uptime"], row["checks"], -row["rtt_ms"]) > \
                        (old["uptime"], old["checks"], -old["rtt_ms"]):
                    merged[ident] = row
        except Exception as exc:
            errors += 1
            log(f"/proxy source failed: {str(exc)[:120]}")
    rows = list(merged.values())
    if len(rows) < 8:
        raise ValueError("proxy sources returned too few rows")
    fastest = _proxy_pick(rows, key=lambda r: (r["rtt_ms"], -r["uptime"], -r["checks"]))
    fastest_ids = {(r["server"], r["port"], r["secret"]) for r in fastest}
    stable = _proxy_pick(rows, key=lambda r: (-r["uptime"], -r["checks"], r["rtt_ms"]),
                         exclude=fastest_ids)
    lines = ["# 🔌 پروکسی‌های تلگرام", "",
             f"> تازه گرفته شد: {_local_now()}"]
    if errors:
        lines += ["", "> ⚠️ یکی از منبع‌ها جواب نداد؛ لیست از منبع سالم ساخته شد."]
    for title, picked in (("⚡ سریع‌ترین‌ها", fastest),
                          ("🛡️ پایدارترین‌ها", stable)):
        lines += ["", f"## {title}", "",
                  "| # | کشور | پینگ | پایداری | اتصال |",
                  "|---|---|---|---|---|"]
        for i, row in enumerate(picked, 1):
            country = str(row["country"]).replace("\\", "").replace("|", "/")
            url = (f"https://t.me/proxy?server={row['server']}"
                   f"&port={row['port']}&secret={row['secret']}")
            lines.append(f"| {i} | {country} | {row['rtt_ms']:.0f} ms | "
                         f"{row['uptime'] * 100:.1f}% | [اتصال]({url}) |")
    lines += ["", "> روی «اتصال» بزن و اتصال پروکسی را در تلگرام تأیید کن. "
              "اگر یکی وصل نشد، بعدی را امتحان کن."]
    return "\n".join(lines)


def _clean_configs(text):
    configs, seen = [], set()
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line.lower().startswith(_CONFIG_SCHEMES):
            continue
        line = line.split("#", 1)[0].strip()  # drop #remark fragment
        if len(line) > 512 or " " in line or "\t" in line or line in seen:
            continue
        seen.add(line); configs.append(line)
    return configs


def vpn_text():
    """Fresh V2Ray configs; raises if sources give too little."""
    sections, errors = {}, 0
    for key, url in (("fastest", _CONFIG_FAST_URL),
                     ("verified", _CONFIG_VERIFIED_URL)):
        try:
            sections[key] = _clean_configs(_fetch_fresh(url, "text/plain"))
        except Exception as exc:
            errors += 1; sections[key] = []
            log(f"/vpn source failed: {str(exc)[:120]}")
    fastest = sections["fastest"][:8]
    verified = [c for c in sections["verified"] if c not in set(fastest)][:8]
    if len(fastest) + len(verified) < 4:
        raise ValueError("config sources returned too few rows")
    lines = ["# 🔐 کانفیگ‌های رایگان VPN", "",
             f"> تازه گرفته شد: {_local_now()}"]
    if errors:
        lines += ["", "> ⚠️ یکی از منبع‌ها جواب نداد؛ لیست از منبع سالم ساخته شد."]
    for title, picked in (("⚡ سریع‌ترین‌های تست‌شده", fastest),
                          ("✅ تأییدشده‌ها", verified)):
        if picked:
            lines += ["", f"## {title}"]
            for config in picked:
                lines += ["", "```", config, "```"]
    lines += ["", f"[لینک سابسکریپشن همه کانفیگ‌های تأییدشده]({_CONFIG_SUB_URL})",
              "", "> هر کانفیگ را جدا کپی کن و توی برنامه‌ات وارد کن. "
              "اگر یکی وصل نشد، بعدی را امتحان کن.",
              "> ⚠️ این‌ها کانفیگ عمومی رایگان‌اند؛ برای کار حساس استفاده نکن."]
    return "\n".join(lines)


_TOR_SOURCES = (
    ("obfs4", "https://raw.githubusercontent.com/ConnectX-S/BridgeAtlas/main/bridges/obfs4_tested.txt"),
    ("WebTunnel", "https://raw.githubusercontent.com/ConnectX-S/BridgeAtlas/main/bridges/webtunnel_tested.txt"),
    ("Vanilla", "https://raw.githubusercontent.com/ConnectX-S/BridgeAtlas/main/bridges/vanilla_tested.txt"),
)

def tor_text():
    """Fresh tested Tor bridges from BridgeAtlas, no cache."""
    import random
    lines = ["# 🧅 بریج‌های تور", "", f"> تازه گرفته شد: {_local_now()}"]
    total = 0
    for title, url in _TOR_SOURCES:
        try:
            rows = [r.strip() for r in _fetch_fresh(url, "text/plain").splitlines() if r.strip()]
        except Exception as exc:
            log(f"/tor source failed {title}: {str(exc)[:120]}")
            rows = []
        if not rows:
            continue
        random.shuffle(rows)
        picked = rows[:8]
        total += len(picked)
        lines += ["", f"## {title}"]
        for row in picked:
            lines += ["", "```", row, "```"]
    if total < 4:
        raise ValueError("tor sources returned too few rows")
    lines += ["", "[سایت BridgeAtlas](https://connectx-s.github.io/BridgeAtlas/)",
              "", "[نسخه AMP برای نت ملی](https://connectx--s-github-io.cdn.ampproject.org/c/s/ConnectX-S.github.io/BridgeAtlas/amp/)",
              "", "[ریپوی گیت‌هاب](https://github.com/ConnectX-S/BridgeAtlas/)",
              "", "> هر بریج را جدا کپی کن و توی Tor Browser وارد کن. اگر یکی وصل نشد، بعدی را امتحان کن."]
    return "\n".join(lines)


def _send_fresh_command(cmd, chat_id, thread, message_id):
    """Short-lived thread: fetch fresh, reply Rich, then die. No cache."""
    try:
        payload = {"chat_id": chat_id, "action": "typing"}
        if thread: payload["message_thread_id"] = thread
        api("sendChatAction", payload, timeout=10)
    except Exception:
        pass
    try:
        text = proxy_text() if cmd == "/proxy" else tor_text() if cmd == "/tor" else vpn_text()
        rich = True
    except Exception as exc:
        log(f"{cmd} fresh fetch failed: {str(exc)[:160]}")
        text = (f"منبع {cmd} الان جواب نداد؛ لیست قدیمی هم نگه نمی‌دارم. "
                f"کمی بعد دوباره {cmd} بزن.")
        rich = False
    send_text(chat_id, text, thread, message_id, rich=rich)
    log(f"answered {cmd} chat={chat_id}")


BOT_COMMANDS = CFG["bot_commands"]


def register_commands():
    results = []
    for scope in (None, {"type": "all_private_chats"}):
        payload = {"commands": BOT_COMMANDS}
        if scope:
            payload["scope"] = scope
        results.append(api("setMyCommands", payload, timeout=20))
    # setMyCommands overwrites the whole menu: always register the full
    # configured list, never a subset.
    menu_ok = True
    for uid in ALLOW_USERS:
        menu = api("setChatMenuButton",
                   {"chat_id": uid, "menu_button": {"type": "commands"}},
                   timeout=20)
        menu_ok = menu_ok and bool(menu.get("ok"))
    ok = all(r.get("ok") for r in results) and menu_ok
    log(f"registered bot commands {[c['command'] for c in BOT_COMMANDS]} "
        f"ok={ok}")
    return results[-1]


QUOTA_INSTRUCTION = CFG["quota_instruction"]


def _recent_logs_text(limit_lines=30, limit_chars=3400):
    """Bounded, redacted tail of the daemon log for /logs."""
    try:
        lines = (BRIDGE / "daemon.log").read_text(
            encoding="utf-8", errors="replace").splitlines()[-limit_lines:]
    except Exception:
        lines = []
    if not lines:
        return "# 📜 لاگ بریج\n\n> لاگی پیدا نشد."
    text = "\n".join(lines)
    # Redact anything secret-like before it leaves the daemon.
    text = re.sub(r"bot\d{6,}:[A-Za-z0-9_-]+", "bot<redacted>", text)
    text = re.sub(r"(?i)(token|api[_-]?key|password|secret|authorization)"
                  r"(\s*[:=]\s*|\s+)\S+", r"\1\2<redacted>", text)
    text = re.sub(r"\b[A-Za-z0-9_-]{40,}\b", "<redacted>", text)
    text = text.replace("```", "'''")
    if len(text) > limit_chars:
        text = text[-limit_chars:]
        text = text[text.find("\n") + 1:] if "\n" in text else text
    return f"# 📜 لاگ بریج\n\n```\n{text}\n```"


RICH_FORMAT_INSTRUCTION = (
    "درخواست /rich است: فقط قالب و ساختار متن منبع را بازنویسی کن و آن را بر اساس "
    "خود محتوایش به بهترین شکل Telegram Rich دربیاور؛ قالب آماده یا کش‌شده استفاده نکن. "
    "ساختار را از خود متن انتخاب کن: تیتر مناسب، خلاصه کوتاه در بلاک‌کوت فقط اگر به متن می‌خورد، "
    "بخش‌بندی، جدول برای داده ساخت‌یافته/کلید-مقدار/مقایسه، لیست برای موارد، "
    "بلاک کد برای کامند و کد، جزئیات یا پانویس فقط وقتی واقعاً مفید است، و بولد/زیرخط/اسپویلر کم و به‌جا. "
    "همه واقعیت‌ها، عددها، لینک‌ها، کد و معنای متن را دقیق حفظ کن؛ هیچ واقعیت تازه‌ای اضافه نکن و "
    "درباره قالب‌بندی توضیح نده. زبان و جهت متن منبع را نگه دار. "
    "خروجی فقط متن Rich نهایی باشد و فایل پاسخ را دقیقاً با {\"text\": \"...\", \"rich\": true} بنویس."
)


def _rich_message_text(value):
    """Extract markdown/text from a Telegram rich_message payload."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("markdown", "text", "html"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
        parts = [_rich_message_text(v) for v in value.values()]
        return "\n".join(p for p in parts if p.strip())
    if isinstance(value, list):
        return "\n".join(p for p in (_rich_message_text(v) for v in value) if p.strip())
    return ""


def _rich_source(msg, text, cap=12000):
    """Inline source after /rich, else the replied message's full text."""
    src = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if not src and msg.get("reply_to_message"):
        rm = msg["reply_to_message"]
        src = (rm.get("text") or rm.get("caption") or
               _rich_message_text(rm.get("rich_message")) or "").strip()
    truncated = len(src) > cap
    return (src[:cap] if truncated else src), truncated


def handle_message(msg):
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    chat_id, user_id = chat.get("id"), sender.get("id")
    if user_id not in ALLOW_USERS or (ALLOW_CHATS and chat_id not in ALLOW_CHATS):
        return
    thread = msg.get("message_thread_id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if cmd == "/cancel":
        n = cancel_all(chat_id, thread)
        send_text(chat_id, f"کنسل شد ✅ ({n} درخواست)" if n else "صف خالیه ✅",
                  thread, msg.get("message_id"))
        return
    if cmd == "/start":
        send_text(chat_id, "سلام 👋 بریج وصله، پیام بده.", thread)
        return
    if cmd == "/help":
        lines = ["سلام 👋", "پیام، عکس، ویس، موزیک، ویدیو و فایل بفرست.",
                 "/status وضعیت بریج", "/quota سهمیه", "/logs لاگ بریج",
                 "/cancel کنسل صف",
                 "/rich متن را بر اساس محتوایش Rich می‌کند (متن بعدش یا ریپلای)",
                 "/vpn کانفیگ تازه VPN", "/proxy پروکسی تازه تلگرام",
                 "/tor بریج تازه تور (هر سه هر بار تازه گرفته می‌شوند)"]
        send_text(chat_id, chr(10).join(lines), thread)
        return
    if cmd == "/status":
        q = len(list((QUEUE / "requests").glob("*.json")))
        send_text(chat_id, f"بریج سالمه ✅ صف: {q}", thread)
        return
    if cmd == "/quota":
        # Daemon cannot read live quota itself; one normal worker request.
        rid = str(uuid.uuid4())
        _queue_request(msg, rid, None, extra_instruction=QUOTA_INSTRUCTION,
                       text_override="سهمیه زنده را در جدول Rich بگو.",
                       kind="quota", extra_fields={"quota": True})
        return
    if cmd == "/logs":
        send_text(chat_id, _recent_logs_text(), thread,
                  msg.get("message_id"), rich=True)
        return
    if cmd == "/rich":
        # Actually rich-format from the content itself,
        # chosen per text by the worker. No cached/ready templates, no
        # cache files, no background work: one normal queue request,
        # only when the command is tapped.
        src, truncated = _rich_source(msg, text)
        if not src:
            send_text(chat_id,
                      "متن را بعد از /rich بفرست، یا روی یک پیام ریپلای کن و /rich بزن.",
                      thread, msg.get("message_id"))
            return
        rid = str(uuid.uuid4())
        note = ("\n\n[توجه: متن منبع به 12000 نویسه محدود شد و ادامه‌اش بریده شده است.]"
                if truncated else "")
        req_text = ("این متن را فقط از نظر قالب و ساختار، به بهترین شکل Telegram Rich "
                    "بازنویسی کن:\n\n--- متن منبع ---\n" + src + note +
                    "\n--- پایان متن منبع ---")
        _queue_request(msg, rid, None, extra_instruction=RICH_FORMAT_INSTRUCTION,
                       text_override=req_text, kind="rich_format",
                       extra_fields={"rich_format": True,
                                     "source_truncated": truncated})
        return
    if cmd in ("/vpn", "/proxy", "/tor") and CFG.get("enable_fresh_commands"):
        # Fresh fetch per tap in a short-lived thread; polling stays free
        # and /cancel remains instant. No cache, no background loop.
        threading.Thread(target=_send_fresh_command,
                         args=(cmd, chat_id, thread, msg.get("message_id")),
                         daemon=True).start()
        return
    if text in INSTANT and not any(k in msg for k in ("photo", "document", "voice")):
        send_text(chat_id, INSTANT[text], thread, msg.get("message_id"))
        history_add("user", text, chat_id, thread)
        history_add("assistant", INSTANT[text], chat_id, thread)
        return
    rid = str(uuid.uuid4())
    if any(k in msg for k in ("photo","document","voice","audio","video",
                              "animation","sticker","video_note")):
        send_thinking(rid, chat_id, thread)
        threading.Thread(target=_queue_with_media, args=(msg, rid), daemon=True).start()
        return
    _queue_request(msg, rid, None)


def _queue_with_media(msg, rid):
    try:
        media = download_media(msg, rid)
    except Exception as e:
        media = {"kind": "media", "error": str(e)[:150]}
    _queue_request(msg, rid, media)


def _queue_request(msg, rid, media, extra_instruction=None,
                   text_override=None, kind=None, extra_fields=None):
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    chat_id, user_id = chat.get("id"), sender.get("id")
    thread = msg.get("message_thread_id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    reply_ctx = None
    if msg.get("reply_to_message"):
        rm = msg["reply_to_message"]
        reply_ctx = {"text": (rm.get("text") or rm.get("caption") or "")[:600],
                     "from": (rm.get("from") or {}).get("username")}
    kinds = [k for k in ("photo","video","voice","audio","document","animation",
             "sticker","video_note","location","venue","contact","poll","dice",
             "game","invoice","successful_payment","new_chat_members",
             "left_chat_member","pinned_message","forum_topic_created") if k in msg]
    req = {"id": rid, "kind": kind or "message", "chat_id": chat_id, "user_id": user_id,
           "message_id": msg.get("message_id"), "message_thread_id": thread,
           "text": text_override if text_override is not None else text,
           "history": history_tail(chat_id=chat_id, thread=thread),
           "system_prompt": SYSTEM_PROMPT + (("\n\n" + extra_instruction) if extra_instruction else ""),
           "media": media, "reply_to": reply_ctx, "created_at": now_iso(),
           "input_kinds": kinds, "media_group_id": msg.get("media_group_id"),
           "forward_origin": msg.get("forward_origin"),
           "location": msg.get("location"), "venue": msg.get("venue"),
           "contact": msg.get("contact"), "poll": msg.get("poll"),
           "dice": msg.get("dice"), "sticker": msg.get("sticker"),
           "entities": msg.get("entities") or msg.get("caption_entities"),
           "raw": msg, **(extra_fields or {})}
    atomic_write(QUEUE / "requests" / f"{rid}.json", req)
    history_add("user", text or f"[{media['kind'] if media else 'media'}]", chat_id, thread)
    send_thinking(rid, chat_id, thread)
    log(f"queued {rid} chat={chat_id}")


def looks_rich(text):
    return bool(re.search(r"(?m)^#{1,3} |^\|[^\n]+\|\s*$", text or ""))

def deliver_reply(path):
    rid = path.stem
    reply = load_json(path, None)
    if not isinstance(reply, dict):
        path.replace(QUEUE / "failed" / path.name)
        clear_thinking(rid)
        log(f"invalid reply moved to failed {rid}")
        return False
    req = load_json(QUEUE / "requests" / f"{rid}.json", {})
    chat_id = reply.get("chat_id") or req.get("chat_id")
    thread = reply.get("message_thread_id", req.get("message_thread_id"))
    text = reply.get("text") or ""
    rich = bool(reply.get("rich")) or looks_rich(text)
    ok = True
    if text and req.get("kind") == "channel_post":
        log(f"suppressed channel text reply {rid}")
        text = ""
    if text:
        r = send_text(chat_id, text, thread, req.get("message_id"), rich=rich,
                      buttons=reply.get("buttons"),
                      rich_buttons=reply.get("rich_buttons"))
        ok = bool(r and r.get("ok"))
        if ok:
            history_add("assistant", text, chat_id, thread)
    for act in reply.get("actions") or []:
        r = do_action(chat_id, thread, req, act)
        ok = ok and bool(r.get("ok"))
        if not r.get("ok"): log(f"action failed {act.get('type')}: {r.get('description')}")
    for att in reply.get("attachments") or []:
        r = send_file(chat_id, att.get("type", "document"),
                      att.get("file_path") or att.get("path", ""),
                      att.get("caption"), thread)
        ok = ok and bool(r.get("ok"))
    if ok:
        attempts.pop(rid, None)
        clear_thinking(rid)
        path.unlink(missing_ok=True)
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        log(f"delivered reply {rid}")
    else:
        n = attempts.get(rid, 0) + 1; attempts[rid] = n
        log(f"reply delivery failed {rid} attempt {n}")
        if n >= 8:
            attempts.pop(rid, None)
            path.replace(QUEUE / "failed" / path.name)
            (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
            (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
            clear_thinking(rid)
            log(f"reply moved to failed {rid}")
        else:
            time.sleep(min(2 * n, 10))
    return ok


def outbound_attachments(data):
    """Normalize outbound file_path + attachments[] (both supported).

    Regression guard: an earlier version silently ignored
    attachments[] in outbound files and logged success anyway.
    """
    out = []
    if data.get("file_path") or data.get("path"):
        out.append({"type": data.get("type", "document"),
                    "file_path": data.get("file_path") or data.get("path"),
                    "caption": data.get("caption"),
                    "caption_parse_mode": data.get("caption_parse_mode")})
    for att in data.get("attachments") or []:
        att = dict(att)
        att["file_path"] = att.get("file_path") or att.get("path", "")
        out.append(att)
    return out


def deliver_outbound(path):
    data = load_json(path, None)
    if not isinstance(data, dict):
        path.unlink(missing_ok=True); return
    chat_id = data.get("chat_id")
    thread = data.get("message_thread_id")
    ok = True
    for att in outbound_attachments(data):
        r = send_file(chat_id, att.get("type", "document"),
                      att.get("file_path", ""), att.get("caption"), thread,
                      att.get("caption_parse_mode"))
        ok = ok and bool(r.get("ok"))
        if not r.get("ok"):
            log(f"outbound attachment failed: {r.get('description')}")
    for act in data.get("actions") or []:
        r = do_action(chat_id, thread, {}, act)
        ok = ok and bool(r.get("ok"))
    if data.get("text"):
        rich = bool(data.get("rich")) or looks_rich(data["text"])
        r = send_text(chat_id, data["text"], thread, rich=rich, buttons=data.get("buttons"),
                          rich_buttons=data.get("rich_buttons"))
        ok = ok and bool(r and r.get("ok"))
    if ok:
        attempts.pop(path.stem, None)
        path.unlink(missing_ok=True); log(f"delivered outbound {path.stem}")
    else:
        n = attempts.get(path.stem, 0) + 1; attempts[path.stem] = n
        log(f"outbound failed {path.stem} attempt {n}")
        if n >= 8:
            attempts.pop(path.stem, None)
            path.replace(QUEUE / "failed" / path.name)
            log(f"outbound moved to failed {path.stem}")
        else:
            time.sleep(min(2 * n, 10))


def reply_loop():
    """Poll replies/outbound every 500ms; sweeper for orphans every 15s."""
    last_sweep = 0
    while True:
        try:
            for p in sorted((QUEUE / "replies").glob("*.json")):
                deliver_reply(p)
            for p in sorted((QUEUE / "outbound").glob("*.json")):
                deliver_outbound(p)
            if time.time() - last_sweep >= 15:
                last_sweep = time.time()
                # Orphan replies (request gone) already handled above via
                # default chat; drop thinking entries with no request/reply.
                for rid in list(thinking_map()):
                    if not (QUEUE / "requests" / f"{rid}.json").exists() and \
                       not (QUEUE / "replies" / f"{rid}.json").exists():
                        clear_thinking(rid)
                (BRIDGE / "heartbeat").write_text(str(int(time.time())))
        except Exception as e:
            log(f"reply_loop error {e}")
        time.sleep(0.5)



def queue_generic(kind, user_id, chat_id, thread, text, raw, message_id=None):
    if user_id not in ALLOW_USERS:
        return
    rid = str(uuid.uuid4())
    req = {"id": rid, "kind": kind, "chat_id": chat_id,
           "user_id": user_id, "message_id": message_id,
           "message_thread_id": thread, "text": text or "",
           "history": history_tail(chat_id=chat_id, thread=thread), "system_prompt": SYSTEM_PROMPT,
           "input_kinds": [kind], "raw": raw, "created_at": now_iso()}
    atomic_write(QUEUE / "requests" / f"{rid}.json", req)
    if not ALLOW_CHATS or chat_id in ALLOW_CHATS:
        send_thinking(rid, chat_id, thread)
    log(f"queued {kind} {rid}")

def handle_update(upd):
    if upd.get("message"):
        handle_message(upd["message"]); return
    if upd.get("edited_message"):
        m = dict(upd["edited_message"]); m["_edited"] = True; handle_message(m); return
    if upd.get("channel_post") or upd.get("edited_channel_post"):
        m = upd.get("channel_post") or upd.get("edited_channel_post")
        chat_id = (m.get("chat") or {}).get("id")
        # Optional, disabled by default: queue posts only from channels
        # explicitly listed in channel_post_chat_ids. Text replies to
        # channel_post requests are suppressed in deliver_reply (silent
        # edit/caption workflows); actions still run.
        if chat_id in set(CFG.get("channel_post_chat_ids") or []):
            queue_generic("channel_post", next(iter(ALLOW_USERS), None), chat_id,
                          m.get("message_thread_id"),
                          m.get("text") or m.get("caption") or "", m,
                          m.get("message_id"))
        return
    if upd.get("callback_query"):
        cq = upd["callback_query"]
        api("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=15)
        m = cq.get("message") or {}
        queue_generic("callback_query", (cq.get("from") or {}).get("id"),
                      (m.get("chat") or {}).get("id"), m.get("message_thread_id"),
                      cq.get("data") or "", cq, m.get("message_id"))
        return
    if upd.get("inline_query"):
        iq = upd["inline_query"]
        api("answerInlineQuery", {"inline_query_id": iq["id"], "cache_time": 0,
            "results": [{"type": "article", "id": "1", "title": "Bridge",
                         "input_message_content": {"message_text": iq.get("query") or "…"}}]},
            timeout=15)
        return  # answered inline; queueing would duplicate to private chat
    for kind in ("chosen_inline_result","poll","poll_answer","message_reaction",
                 "message_reaction_count","chat_member","my_chat_member",
                 "chat_join_request","business_message","edited_business_message",
                 "deleted_business_messages","business_connection",
                 "message_reaction","purchased_paid_media","managed_bot"):
        if upd.get(kind) is not None:
            obj = upd[kind] if isinstance(upd[kind], dict) else {}
            user = (obj.get("from") or obj.get("user") or {})
            chat = obj.get("chat") or {}
            if user.get("id") in ALLOW_USERS:
                queue_generic(kind, user.get("id"), chat.get("id"),
                              None, "", obj)
            return

def main():
    _lock_f = open(BRIDGE / "daemon.instance.lock", "w")
    try:
        fcntl.flock(_lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another daemon instance running; exiting"); return
    state = load_json(STATE, None)
    if not isinstance(state, dict) or not state.get("offset"):
        r = api("getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
        last = (r.get("result") or [{}])[-1]
        offset = (last.get("update_id", 0) + 1) if last else 0
        atomic_write(STATE, {"offset": offset})
        log(f"fresh state, backlog skipped offset={offset}")
    else:
        offset = state.get("offset", 0)
    threading.Thread(target=reply_loop, daemon=True).start()
    try:
        register_commands()
    except Exception as e:
        log(f"register commands failed {e}")
    log(f"daemon start offset={offset}")
    while True:
        (BRIDGE / "heartbeat").write_text(str(int(time.time())))
        r = api("getUpdates", {"offset": offset, "timeout": 25,
                               "allowed_updates": ["message","edited_message",
                                 "channel_post","edited_channel_post","callback_query",
                                 "inline_query","chosen_inline_result","poll","poll_answer",
                                 "message_reaction","message_reaction_count","chat_member",
                                 "my_chat_member","chat_join_request"]},
                timeout=35)
        if not r.get("ok"):
            log(f"getUpdates error {r.get('description')}")
            retry_after = (r.get("parameters") or {}).get("retry_after") or 0
            time.sleep(min(max(2, retry_after + 1), 60)); continue
        for upd in r.get("result", []):
            offset = max(offset, upd["update_id"] + 1)
            try:
                handle_update(upd)
            except Exception as e:
                log(f"handle error {e}")
            atomic_write(STATE, {"offset": offset})


if __name__ == "__main__":
    main()
