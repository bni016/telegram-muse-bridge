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
import fcntl, html, json, os, re, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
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
    "timezone": "UTC", "attachment_root": "outbox", "language": "fa",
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
    "enable_fresh_commands": False,
}
KNOWN_CONFIG_KEYS = set(DEFAULTS)
_TOKEN_RE = re.compile(r"\d+:[\w-]{30,}")


def load_config(path=CONFIG_PATH):
    """Load config. A missing file yields defaults (validate_config() then
    fails loudly in main); a present-but-malformed file is FATAL -- never
    silently fall back to defaults (that made a silent, dead bot)."""
    cfg = dict(DEFAULTS)
    path = Path(path)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise SystemExit(f"FATAL: config {path} is not valid JSON: {e}. "
                             "Fix it (see config.example.json) and restart.")
        if not isinstance(data, dict):
            raise SystemExit(f"FATAL: config {path} must contain a JSON object.")
        unknown = sorted(set(data) - KNOWN_CONFIG_KEYS)
        if unknown:
            print(f"WARNING: unknown config keys ignored: {unknown}",
                  file=sys.stderr, flush=True)
        cfg.update({k: v for k, v in data.items() if k in KNOWN_CONFIG_KEYS})
    cfg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("bot_token") or ""
    return cfg


def validate_config(cfg):
    """Loud startup validation; exits with every problem listed."""
    errs = []
    tok = cfg.get("bot_token")
    if not isinstance(tok, str) or not _TOKEN_RE.fullmatch(tok or ""):
        errs.append("bot_token missing/placeholder/malformed: set a real token "
                    "via TELEGRAM_BOT_TOKEN env (preferred) or config bot_token, "
                    "format '<digits>:<30+ chars>'")
    for key in ("allowed_user_ids", "allowed_chat_ids", "channel_post_chat_ids"):
        v = cfg.get(key)
        if not isinstance(v, list) or any(
                not isinstance(x, int) or isinstance(x, bool) for x in v):
            errs.append(f"{key} must be a list of integer ids "
                        f"(numeric strings like \"123\" are rejected; use 123)")
    if isinstance(cfg.get("allowed_user_ids"), list) and not cfg["allowed_user_ids"]:
        errs.append("allowed_user_ids must be non-empty (your numeric Telegram user id)")
    for key in ("queue_dir", "system_prompt", "thinking_text", "timezone",
                "attachment_root", "quota_instruction"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            errs.append(f"{key} must be a non-empty string")
    if cfg.get("language") not in ("fa", "en"):
        errs.append('language must be "fa" or "en"')
    try:
        ZoneInfo(str(cfg.get("timezone")))
    except Exception:
        errs.append(f"timezone {cfg.get('timezone')!r} is not a valid IANA timezone")
    for key, lo in (("history_limit", 0), ("history_char_cap", 0),
                    ("max_download_mb", 1), ("max_upload_mb", 1)):
        v = cfg.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < lo:
            errs.append(f"{key} must be an integer >= {lo}")
    for key in ("rich_rtl", "enable_fresh_commands"):
        if not isinstance(cfg.get(key), bool):
            errs.append(f"{key} must be true or false")
    ir = cfg.get("instant_replies")
    if not isinstance(ir, dict) or any(not isinstance(k, str) or
                                       not isinstance(v, str) for k, v in ir.items()):
        errs.append("instant_replies must be an object of string -> string")
    bc = cfg.get("bot_commands")
    if not isinstance(bc, list) or any(
            not isinstance(c, dict)
            or not re.fullmatch(r"[a-z0-9_]{1,32}", str(c.get("command", "")))
            or not isinstance(c.get("description"), str)
            or not (1 <= len(c["description"]) <= 256) for c in bc):
        errs.append("bot_commands must be a list of {command: [a-z0-9_]{1,32}, "
                    "description: 1-256 chars}")
    if errs:
        raise SystemExit("FATAL: invalid bridge config:\n- " + "\n- ".join(errs))
    return cfg
CFG = load_config()
QUEUE = Path(CFG["queue_dir"]) if isinstance(CFG.get("queue_dir"), str) else Path("./queue")
if not QUEUE.is_absolute():
    QUEUE = BRIDGE / QUEUE
for d in ("requests", "replies", "claims", "outbound", "failed", "media"):
    (QUEUE / d).mkdir(parents=True, exist_ok=True)
STATE = BRIDGE / "state.json"
HISTORY = BRIDGE / "history.jsonl"
THINKING = BRIDGE / "thinking.json"
ALLOW_USERS = set(CFG["allowed_user_ids"]) if isinstance(CFG.get("allowed_user_ids"), list) else set()
ALLOW_CHATS = set(CFG["allowed_chat_ids"]) if isinstance(CFG.get("allowed_chat_ids"), list) else set()
SYSTEM_PROMPT = CFG["system_prompt"] if isinstance(CFG.get("system_prompt"), str) else ""
INSTANT = CFG.get("instant_replies") if isinstance(CFG.get("instant_replies"), dict) else {}
lock = threading.RLock()
thinking_lock = threading.RLock()
_log_lock = threading.Lock()
attempts = {}  # legacy in-memory mirror; authoritative state is in-file
_att = CFG.get("attachment_root") if isinstance(CFG.get("attachment_root"), str) else "outbox"
ATTACHMENT_ROOT = Path(_att).expanduser()
if not ATTACHMENT_ROOT.is_absolute():
    ATTACHMENT_ROOT = (BRIDGE / ATTACHMENT_ROOT)
ATTACHMENT_ROOT = ATTACHMENT_ROOT.resolve()
try:
    ATTACHMENT_ROOT.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
TOKEN = CFG["bot_token"] if isinstance(CFG.get("bot_token"), str) else ""
LOG_PATH = BRIDGE / "daemon.log"
CANCELLED_PATH = BRIDGE / "cancelled.json"
CHANNEL_CHATS = set(CFG.get("channel_post_chat_ids") or []) \
    if isinstance(CFG.get("channel_post_chat_ids"), list) else set()


def allowed_outbound_chats():
    """Chats the daemon may ever send to / act in: explicitly allowed chats,
    allowed users' private chats (chat_id == user_id), channel-post chats.
    Empty allowed_chat_ids therefore means private chats + channels only."""
    return set(ALLOW_CHATS) | set(ALLOW_USERS) | set(CHANNEL_CHATS)


def chat_allowed(chat_id):
    return (isinstance(chat_id, int) and not isinstance(chat_id, bool)
            and chat_id in allowed_outbound_chats())


def scrub(text):
    """Remove the bot token (and secret-shaped strings) from any text that
    may be logged, stored in queue JSON, or sent back via /logs."""
    t = str(text)
    if TOKEN:
        t = t.replace(TOKEN, "<redacted>").replace(f"bot{TOKEN}", "bot<redacted>")
    t = re.sub(r"bot\d{5,}:[\w-]{20,}", "bot<redacted>", t)
    t = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", t)
    t = re.sub(r"(?i)\b(token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*|\s+)\S+",
               r"\1\2<redacted>", t)
    t = re.sub(r"(https?://)[^/@\s:]+:[^/@\s]+@", r"\1<redacted>@", t)
    return t


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat()} {scrub(msg)}"
    print(line, flush=True)
    # Daemon writes its own log (0600) so /logs works however it was started.
    try:
        with _log_lock:
            fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            try:
                os.chmod(LOG_PATH, 0o600)
                if LOG_PATH.stat().st_size > 2 * 1024 * 1024:  # rotate tail
                    tail = LOG_PATH.read_bytes()[-512 * 1024:]
                    fd = os.open(LOG_PATH, os.O_WRONLY | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(tail[tail.find(b"\n") + 1:])
            except Exception:
                pass
    except Exception:
        pass


_API_MAX_BYTES = 10 * 1024 * 1024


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
            body = r.read(_API_MAX_BYTES + 1)
            if len(body) > _API_MAX_BYTES:
                return {"ok": False, "description": "telegram response too large"}
            return json.loads(body.decode())
    except urllib.error.HTTPError as e:
        try:
            body = e.read(_API_MAX_BYTES + 1)
            out = json.loads(body.decode())
            if isinstance(out, dict) and out.get("description"):
                out["description"] = scrub(out["description"])[:300]
            return out
        except Exception:
            return {"ok": False, "description": f"HTTP {e.code}",
                    "error_code": e.code}
    except Exception as e:
        return {"ok": False, "description": scrub(str(e))[:200]}


def atomic_write(path, obj):
    """Atomic JSON write, 0600 (queue/state may hold private content)."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat()


def _utf16_len(text):
    """Telegram limits are UTF-16 code units, not Python characters."""
    return len(text.encode("utf-16-le")) // 2


def _split_utf16(text, limit):
    out, cur, n = [], "", 0
    for ch in text:
        w = 2 if ord(ch) > 0xFFFF else 1
        if cur and n + w > limit:
            out.append(cur); cur, n = "", 0
        cur += ch; n += w
    if cur or not out:
        out.append(cur)
    return out


def _chunk_text(text, limit=3900, rich=False):
    """Split on line boundaries so links/configs are never cut in half.
    Lengths are measured in UTF-16 units (Telegram's limit).

    Rich mode treats fenced code blocks and markdown tables as atomic
    blocks: a fence is never split, and an over-limit table splits only
    between rows with its header repeated in the next chunk."""
    if not rich:
        chunks, current = [], ""
        for line in text.splitlines():
            if _utf16_len(line) > limit:
                if current:
                    chunks.append(current); current = ""
                chunks.extend(_split_utf16(line, limit))
                continue
            candidate = f"{current}\n{line}" if current else line
            if _utf16_len(candidate) > limit and current:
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
        if _utf16_len(piece) > limit and block[0].lstrip().startswith("|") \
                and len(block) > 2:
            header = "\n".join(block[:2])
            for row in block[2:]:
                candidate = f"{current}\n{row}" if current else f"{header}\n{row}"
                if _utf16_len(candidate) > limit and current not in ("", header):
                    flush(); current = f"{header}\n{row}"
                else:
                    current = candidate
            continue
        if _utf16_len(piece) > limit:  # oversized fence/line: last resort
            flush()
            chunks.extend(_split_utf16(piece, limit))
            continue
        candidate = f"{current}\n{piece}" if current else piece
        if _utf16_len(candidate) > limit and current:
            flush(); current = piece
        else:
            current = candidate
    flush()
    return chunks or [""]


_BUTTON_STYLES = {"primary", "success", "danger"}


def _valid_button_url(url):
    if not isinstance(url, str):
        return False
    u = urllib.parse.urlparse(url)
    # https only (t.me links are https); no javascript:/data:/http: etc.
    return u.scheme == "https" and bool(u.netloc) and not any(
        c in url for c in ' \t\r\n<>"\'`')


def rich_buttons_markup(buttons):
    """In-text Rich buttons (<tg-button> rows) appended to Rich markdown.
    All attributes/text are HTML-escaped; style is an enum; urls https-only.
    Invalid buttons are skipped, never interpolated raw."""
    rows = []
    for row in buttons or []:
        if not isinstance(row, list):
            continue
        cells = []
        for b in row:
            if not isinstance(b, dict) or not isinstance(b.get("text"), str) \
                    or not b["text"]:
                continue
            style = b.get("style", "primary")
            if style not in _BUTTON_STYLES:
                style = "primary"
            text = html.escape(b["text"], quote=True)
            if b.get("url"):
                if not _valid_button_url(b["url"]):
                    continue
                cells.append(f'<tg-button style="{style}" '
                             f'url="{html.escape(b["url"], quote=True)}">{text}</tg-button>')
            elif b.get("copy_text"):
                if not isinstance(b["copy_text"], str):
                    continue
                cells.append(f'<tg-button style="{style}" '
                             f'copy-text="{html.escape(b["copy_text"], quote=True)}">{text}</tg-button>')
            else:
                data = b.get("callback_data", b["text"])
                if not isinstance(data, str) or not (1 <= len(data.encode()) <= 64):
                    continue
                cells.append(f'<tg-button style="{style}" '
                             f'callback-data="{html.escape(data, quote=True)}">{text}</tg-button>')
        if cells:
            rows.append("<tg-button-row>" + "".join(cells) + "</tg-button-row>")
    return "\n".join(rows)


def _strip_button_markup(text):
    """Plain fallback must not show raw <tg-button> markup."""
    text = re.sub(r"<tg-button(?=[\s>])[^>]*>(.*?)</tg-button>", r"\1", text, flags=re.S)
    return re.sub(r"</?tg-button-row>", "", text)


def send_text(chat_id, text, thread=None, reply_to=None, rich=False, buttons=None,
              rich_buttons=None, progress=None, on_progress=None):
    """Send (chunked) text. progress={"chunks_sent": n} is mutated and
    on_progress() called after each chunk so retries resume mid-text
    instead of duplicating already-delivered chunks. Stops at the first
    failed chunk and returns that result (incl. 429 retry_after)."""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if not text.strip():
        text = "…"
    # Do not .strip(): leading/trailing code indentation is content.
    use_rich = bool((rich or rich_buttons) and not buttons)
    chunks = _chunk_text(text, rich=use_rich)
    if use_rich and rich_buttons:
        markup = rich_buttons_markup(rich_buttons)
        if markup:
            # Button block stays whole in the final chunk (or its own).
            if _utf16_len(chunks[-1]) + 2 + _utf16_len(markup) <= 3900:
                chunks[-1] = chunks[-1] + "\n\n" + markup
            else:
                chunks.append(markup)
    sent = 0
    if isinstance(progress, dict):
        sent = min(int(progress.get("chunks_sent") or 0), len(chunks))
    last = {"ok": True, "result": {}}
    for idx in range(sent, len(chunks)):
        chunk = chunks[idx]
        if use_rich:
            rich_payload = {"chat_id": chat_id,
                    **({"message_thread_id": thread} if thread else {}),
                    "rich_message": {"markdown": chunk, "is_rtl": bool(CFG.get("rich_rtl"))}}
            if reply_to and idx == 0:
                rich_payload["reply_parameters"] = {"message_id": reply_to}
            r = api("sendRichMessage", rich_payload)
            if r.get("ok"):
                last = r
                if isinstance(progress, dict):
                    progress["chunks_sent"] = idx + 1
                    if on_progress: on_progress()
                continue
            # plain fallback for this chunk only, markup stripped
            chunk = _strip_button_markup(chunk)
        payload = {"chat_id": chat_id, "text": chunk,
                   "link_preview_options": {"is_disabled": True}}
        if thread: payload["message_thread_id"] = thread
        if reply_to and idx == 0:  # reply_parameters on first chunk only
            payload["reply_parameters"] = {"message_id": reply_to}
        if buttons and idx == len(chunks) - 1:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        last = api("sendMessage", payload)
        if not last.get("ok") and reply_to and idx == 0:
            payload.pop("reply_parameters", None)
            last = api("sendMessage", payload)
        if not last.get("ok"):
            return last
        if isinstance(progress, dict):
            progress["chunks_sent"] = idx + 1
            if on_progress: on_progress()
    return last


_DENIED_BASENAMES = {"config.json", ".env", "history.jsonl", "state.json",
                     "thinking.json", "daemon.log", "cancelled.json",
                     "daemon.instance.lock", "heartbeat"}


def validate_attachment_path(file_path):
    """Return (resolved_path, None) or (None, error). Symlink-resolved path
    must stay under attachment_root; bridge state/config/queue files are
    hard-denied even if a user points attachment_root at the bridge dir."""
    if not isinstance(file_path, str) or not file_path:
        return None, "attachment file_path missing"
    try:
        p = Path(file_path).expanduser().resolve()
        root = ATTACHMENT_ROOT.resolve()
        p.relative_to(root)
    except Exception:
        return None, "attachment outside attachment_root blocked"
    if p.name in _DENIED_BASENAMES or p.name.startswith(".env") \
            or p.suffix == ".log" or "queue" in p.parts:
        return None, "attachment is a protected bridge file; blocked"
    if not p.is_file():
        return None, "file not found"
    try:
        if p.stat().st_size > CFG["max_upload_mb"] * 1024 * 1024:
            return None, "file over upload limit"
    except Exception as e:
        return None, scrub(str(e))[:150]
    return p, None


def _truncate_caption(caption, limit=1024):
    if not caption or len(caption) <= limit:
        return caption
    cut = caption[:limit]
    cut = re.sub(r"&[#A-Za-z0-9]*$", "", cut)  # partial HTML entity
    return cut.rstrip()


def send_file(chat_id, kind, file_path, caption=None, thread=None, caption_parse_mode=None):
    p, err = validate_attachment_path(file_path)
    if err:
        return {"ok": False, "description": err}
    # Open first, then size from the fd; stream at most that many bytes so
    # a growing/swapped file cannot break Content-Length or the cap.
    try:
        fh = open(p, "rb")
        size = os.fstat(fh.fileno()).st_size
    except Exception as e:
        return {"ok": False, "description": scrub(str(e))[:150]}
    if size > CFG["max_upload_mb"] * 1024 * 1024:  # size recheck
        fh.close()
        return {"ok": False, "description": "file over upload limit"}
    method = {"photo": "sendPhoto", "video": "sendVideo", "voice": "sendVoice",
              "audio": "sendAudio", "animation": "sendAnimation",
              "sticker": "sendSticker", "video_note": "sendVideoNote"}.get(kind, "sendDocument")
    field = {"photo": "photo", "video": "video", "voice": "voice",
             "audio": "audio", "animation": "animation",
             "sticker": "sticker", "video_note": "video_note"}.get(kind, "document")
    boundary = uuid.uuid4().hex
    safe_name = re.sub(r'[^\w.\- ]', "_", p.name).strip() or "file"
    parts = []
    def add(name, value):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    add("chat_id", str(chat_id))
    if thread: add("message_thread_id", str(thread))
    caption = _truncate_caption(caption) if isinstance(caption, str) else None
    if caption: add("caption", caption)
    if caption and caption_parse_mode: add("parse_mode", caption_parse_mode)
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
                 f'filename="{safe_name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode())
    prefix = b"".join(parts); suffix = f"\r\n--{boundary}--\r\n".encode()
    class Stream:
        def __init__(self):
            self.f = fh; self.stage = 0; self.remaining = size
            self._buf = b""
        def __len__(self): return len(prefix) + size + len(suffix)
        def read(self, n=-1):
            if n is None or n < 0:
                n = 65536
            while len(self._buf) < n and self.stage < 3:
                if self.stage == 0:
                    self._buf += prefix; self.stage = 1
                elif self.stage == 1:
                    if self.remaining <= 0:
                        self.f.close(); self.stage = 2; continue
                    chunk = self.f.read(min(65536, self.remaining))
                    if not chunk:
                        self.f.close(); self.stage = 2; continue
                    self.remaining -= len(chunk); self._buf += chunk
                else:
                    self._buf += suffix; self.stage = 3
            out, self._buf = self._buf[:n], self._buf[n:]
            return out
    # Stream owns fh and closes it once fully read (api() consumes it).
    return api(method, timeout=300,
               multipart=(Stream(), f"multipart/form-data; boundary={boundary}"))


ACTION_TYPES = {"photo","video","voice","audio","document","animation",
                "sticker","video_note","text","location","venue","contact",
                "poll","dice","reaction","edit","edit_caption","delete",
                "copy","forward","pin","unpin","chat_action"}


def _req(act, field):
    v = act.get(field)
    if v is None or v == "":
        raise ValueError(f"action {act.get('type')!r} missing required field {field!r}")
    return v


def _req_int(act, field):
    v = _req(act, field)
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError(f"action {act.get('type')!r} field {field!r} must be an integer")
    return v


def _req_num(act, field):
    v = _req(act, field)
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        raise ValueError(f"action {act.get('type')!r} field {field!r} must be a number")
    return v


def do_action(chat_id, thread, req, act):
    """All Telegram output types worker can request via reply/outbound actions.
    Missing/invalid fields raise ValueError (caught per-file by the delivery
    loop); a target chat outside the allowlist is refused, never sent."""
    if not isinstance(act, dict):
        raise ValueError("action must be an object")
    t = act.get("type")
    if t not in ACTION_TYPES:
        raise ValueError(f"unknown action {t!r}")
    target = act.get("chat_id") if act.get("chat_id") is not None else chat_id
    if not chat_allowed(target):
        return {"ok": False, "description": f"chat {target} not in outbound allowlist; blocked"}
    base = {"chat_id": target}
    if thread and t not in ("reaction", "edit", "delete", "pin", "unpin"):
        base["message_thread_id"] = thread
    if t in ("photo","video","voice","audio","document","animation","sticker","video_note"):
        if act.get("file_id"):
            m = {"photo":"sendPhoto","video":"sendVideo","voice":"sendVoice","audio":"sendAudio",
                 "document":"sendDocument","animation":"sendAnimation","sticker":"sendSticker",
                 "video_note":"sendVideoNote"}[t]
            payload = {**base, t: act["file_id"]}
            if act.get("caption"):
                payload["caption"] = _truncate_caption(str(act["caption"]))
            return api(m, payload)
        return send_file(base["chat_id"], t, _req(act, "file_path") if not act.get("path") else act["path"],
                         act.get("caption"), thread, act.get("caption_parse_mode"))
    if t == "text":
        if not isinstance(act.get("text", ""), str):
            raise ValueError("text action 'text' must be a string")
        return send_text(base["chat_id"], act.get("text",""), thread,
                         act.get("reply_to"), rich=bool(act.get("rich")),
                         buttons=act.get("buttons"),
                         rich_buttons=act.get("rich_buttons"))
    if t == "location":
        return api("sendLocation", {**base, "latitude": _req_num(act, "latitude"),
                                    "longitude": _req_num(act, "longitude")})
    if t == "venue":
        return api("sendVenue", {**base, "latitude": _req_num(act, "latitude"),
                                 "longitude": _req_num(act, "longitude"),
                                 "title": str(_req(act, "title")),
                                 "address": str(_req(act, "address"))})
    if t == "contact":
        return api("sendContact", {**base, "phone_number": str(_req(act, "phone_number")),
                                   "first_name": str(_req(act, "first_name")),
                                   **({"last_name": act["last_name"]} if act.get("last_name") else {})})
    if t == "poll":
        opts = _req(act, "options")
        if not isinstance(opts, list) or not (2 <= len(opts) <= 12):
            raise ValueError("poll 'options' must be a list of 2-12 options")
        return api("sendPoll", {**base, "question": str(_req(act, "question")),
                                "options": opts,
                                "is_anonymous": bool(act.get("is_anonymous", False)),
                                "allows_multiple_answers": bool(act.get("allows_multiple_answers", False))})
    if t == "dice":
        return api("sendDice", {**base, "emoji": act.get("emoji", "🎲")})
    if t == "reaction":
        mid = act.get("message_id") or (req or {}).get("message_id")
        if not isinstance(mid, int):
            raise ValueError("reaction needs an integer message_id")
        return api("setMessageReaction", {"chat_id": base["chat_id"], "message_id": mid,
                   "reaction": [{"type": "emoji", "emoji": act.get("emoji","👍")}]})
    if t == "edit":
        return api("editMessageText", {"chat_id": base["chat_id"],
                   "message_id": _req_int(act, "message_id"), "text": str(_req(act, "text"))})
    if t == "edit_caption":
        return api("editMessageCaption", {"chat_id": base["chat_id"],
                   "message_id": _req_int(act, "message_id"),
                   "caption": _truncate_caption(str(act.get("caption",""))),
                   **({"caption_entities": act["caption_entities"]} if act.get("caption_entities") else {})})
    if t in ("copy", "forward"):
        from_chat = act.get("from_chat_id") if act.get("from_chat_id") is not None else chat_id
        if not chat_allowed(from_chat):
            return {"ok": False, "description": f"from_chat {from_chat} not in outbound allowlist; blocked"}
        method = "copyMessage" if t == "copy" else "forwardMessage"
        return api(method, {**base, "from_chat_id": from_chat,
                            "message_id": _req_int(act, "message_id")})
    if t == "delete":
        return api("deleteMessage", {"chat_id": base["chat_id"],
                                     "message_id": _req_int(act, "message_id")})
    if t == "pin":
        return api("pinChatMessage", {"chat_id": base["chat_id"],
                                      "message_id": _req_int(act, "message_id")})
    if t == "unpin":
        return api("unpinChatMessage", {"chat_id": base["chat_id"],
                                        "message_id": act.get("message_id")})
    if t == "chat_action":
        return api("sendChatAction", {**base, "action": act.get("action","typing")})
    raise ValueError(f"unknown action {t!r}")  # unreachable; ACTION_TYPES gate


def thinking_map():
    m = load_json(THINKING, {})
    return m if isinstance(m, dict) else {}


def set_thinking(rid, chat_id, msg_id, thread=None):
    with thinking_lock, lock:
        m = thinking_map(); m[rid] = {"chat_id": chat_id, "message_id": msg_id,
                                      "thread": thread}
        atomic_write(THINKING, m)

def send_thinking(rid, chat_id, thread=None):
    # One shared Thinking... per chat+thread; the whole check-send-record
    # sequence holds thinking_lock so concurrent requests cannot double-post.
    with thinking_lock:
        for info in thinking_map().values():
            if info.get("chat_id") == chat_id and info.get("thread") == thread:
                set_thinking(rid, chat_id, info["message_id"], thread)
                return
        r = send_text(chat_id, CFG["thinking_text"], thread)
        if r and r.get("ok"):
            set_thinking(rid, chat_id, r["result"]["message_id"], thread)


def clear_thinking(rid):
    with thinking_lock, lock:
        m = thinking_map(); info = m.pop(rid, None)
        shared = info and any(v.get("message_id") == info.get("message_id")
                              and v.get("chat_id") == info.get("chat_id")
                              for v in m.values())
        atomic_write(THINKING, m)
    if info and not shared:
        api("deleteMessage", {"chat_id": info["chat_id"],
                              "message_id": info["message_id"]}, timeout=15)


_HISTORY_MAX_LINES = 5000


def history_tail(n=None, chat_id=None, thread=None):
    """Strict chat/thread filtering: entries from another thread (or with no
    thread) never leak into a topic. history_limit 0 means NO history."""
    if n is None:
        n = CFG.get("history_limit", 4)
    if not isinstance(n, int) or n <= 0:
        return []
    try:
        out = []
        for x in HISTORY.read_text(encoding="utf-8").splitlines():
            if not x.strip(): continue
            try:
                e = json.loads(x)
            except Exception:
                continue
            if chat_id is not None and e.get("chat_id") != chat_id: continue
            if thread is not None and e.get("thread") != thread: continue
            out.append({"role": e.get("role"), "text": e.get("text")})
        return out[-n:]
    except Exception:
        return []


def history_add(role, text, chat_id=None, thread=None):
    try:
        cap = CFG.get("history_char_cap", 600)
        line = json.dumps({"role": role,
                           "text": scrub((text or "")[:cap] if isinstance(cap, int) and cap >= 0 else ""),
                           "chat_id": chat_id, "thread": thread},
                          ensure_ascii=False) + "\n"
        fd = os.open(HISTORY, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line)
        os.chmod(HISTORY, 0o600)
        # Cap/rotate: keep the newest lines once the file grows large.
        if HISTORY.stat().st_size > 1024 * 1024:
            lines = HISTORY.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) > _HISTORY_MAX_LINES:
                fd = os.open(HISTORY, os.O_WRONLY | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines[-(_HISTORY_MAX_LINES // 2):]) + "\n")
    except Exception:
        pass


_MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov",
               ".webm", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".wav",
               ".pdf", ".txt", ".zip", ".tgs", ".bin"}
_media_sem = threading.BoundedSemaphore(3)


def download_media(msg, rid):
    """Download first attachment to queue/media; return info or None.
    Bytes are capped while streaming (declared file_size is not trusted),
    partials are deleted, extension is allowlisted, errors are scrubbed
    (the download URL contains the bot token)."""
    kinds = ("photo", "document", "voice", "audio", "video", "animation",
             "sticker", "video_note")
    cap = CFG["max_download_mb"] * 1024 * 1024
    for kind in kinds:
        obj = msg.get(kind)
        if not obj:
            continue
        if kind == "photo":
            obj = obj[-1] if isinstance(obj, list) and obj else {}
        if not isinstance(obj, dict):
            return {"kind": kind, "error": "malformed media object"}
        fid, size = obj.get("file_id"), obj.get("file_size") or 0
        if not fid or size > cap:
            return {"kind": kind, "file_id": fid, "too_big": bool(size > cap)}
        r = api("getFile", {"file_id": fid}, timeout=20)
        if not r.get("ok"):
            return {"kind": kind, "file_id": fid,
                    "error": scrub(r.get("description") or "getFile failed")[:150]}
        fp = (r.get("result") or {}).get("file_path") or ""
        ext = Path(fp).suffix.lower()
        if ext not in _MEDIA_EXTS:
            ext = ".bin"
        dest = QUEUE / "media" / f"{rid}{ext}"
        url = f"https://api.telegram.org/file/bot{TOKEN}/{fp}"
        total = 0
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk: break
                        total += len(chunk)
                        if total > cap:
                            raise ValueError("media exceeds download cap")
                        f.write(chunk)
            return {"kind": kind, "file_id": fid, "path": str(dest)}
        except Exception as e:
            dest.unlink(missing_ok=True)  # never keep partials
            return {"kind": kind, "file_id": fid, "error": scrub(str(e))[:150]}
    return None


def cleanup_media(ttl_days=7):
    cutoff = time.time() - ttl_days * 86400
    try:
        for f in (QUEUE / "media").glob("*"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass


# --- /cancel tombstones: persisted so in-flight workers/media threads
# cannot resurrect cancelled work after a restart. ---------------------
def _load_cancelled():
    m = load_json(CANCELLED_PATH, {})
    return m if isinstance(m, dict) else {}


def is_cancelled(rid):
    with lock:
        return rid in _load_cancelled()


def add_cancelled(rids):
    rids = [r for r in rids if r]
    if not rids:
        return
    with lock:
        m = _load_cancelled()
        now = int(time.time())
        for r in rids:
            m[r] = now
        if len(m) > 500:  # capped: keep newest 500
            m = dict(sorted(m.items(), key=lambda kv: kv[1])[-500:])
        atomic_write(CANCELLED_PATH, m)


_fresh_generation = {}  # chat_id -> int, bumped by /cancel


def cancel_all(chat_id, thread=None):
    """Hard stop for a chat (or one thread): tombstone request ids, remove
    requests/replies/claims AND outbound files for the chat."""
    with lock:
        _fresh_generation[chat_id] = _fresh_generation.get(chat_id, 0) + 1
    n, ids = 0, []
    def matches(data):
        return (isinstance(data, dict) and data.get("chat_id") == chat_id
                and (thread is None or data.get("message_thread_id") == thread))
    for req in list((QUEUE / "requests").glob("*.json")):
        if matches(load_json(req, {})):
            ids.append(req.stem)
            req.unlink(missing_ok=True)
            (QUEUE / "replies" / f"{req.stem}.json").unlink(missing_ok=True)
            (QUEUE / "claims" / f"{req.stem}.claim").unlink(missing_ok=True)
            clear_thinking(req.stem)
            n += 1
    for rep in list((QUEUE / "replies").glob("*.json")):  # orphan replies
        if matches(load_json(rep, {})):
            ids.append(rep.stem)
            rep.unlink(missing_ok=True)
            (QUEUE / "claims" / f"{rep.stem}.claim").unlink(missing_ok=True)
            clear_thinking(rep.stem)
    for out in list((QUEUE / "outbound").glob("*.json")):
        if matches(load_json(out, {})):
            ids.append(out.stem)
            out.unlink(missing_ok=True)
            n += 1
    add_cancelled(ids)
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # -> HTTPError; redirects are never followed (SSRF)


def _fetch_fresh(url, accept):
    """One fresh GET, no caching, NO redirects in either path, https only,
    response capped at _FETCH_MAX_BYTES. requests if present (the egress
    proxy intermittently truncates large urllib bodies), urllib otherwise."""
    if not url.startswith("https://"):
        raise ValueError("fresh source must be https")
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
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=_FETCH_TIMEOUT) as resp:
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


_BAD_LINE_CHARS = set("`<>[]()|\"';\\")


def _clean_configs(text):
    """Strict VPN config lines: known scheme, no whitespace, no backtick or
    markdown/HTML metacharacters -- a line can never break out of its code
    fence or inject Rich markup."""
    configs, seen = [], set()
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line.lower().startswith(_CONFIG_SCHEMES):
            continue
        line = line.split("#", 1)[0].strip()  # drop #remark fragment
        if len(line) > 512 or any(c.isspace() for c in line) \
                or any(c in _BAD_LINE_CHARS for c in line) or line in seen:
            continue
        if "@" not in line and "://" not in line[3:]:
            continue
        seen.add(line); configs.append(line)
    return configs


_TOR_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:/+=@%_~-]*$")


def _clean_tor_rows(text):
    """Strict Tor bridge lines: space-separated tokens of a safe alphabet
    only (transport, address/url, fingerprint, key=value). Backticks,
    markdown/HTML metacharacters and quotes reject the whole line."""
    rows = []
    for raw in str(text).splitlines():
        line = " ".join(raw.split())
        if not line or len(line) > 512:
            continue
        if any(c in _BAD_LINE_CHARS for c in line):
            continue
        tokens = line.split(" ")
        if not (1 <= len(tokens) <= 6) or not all(_TOR_TOKEN.match(t) for t in tokens):
            continue
        if not any(":" in t for t in tokens):  # must carry an address/url
            continue
        rows.append(line)
    return rows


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
            rows = _clean_tor_rows(_fetch_fresh(url, "text/plain"))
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


# language: "fa" (default, original behaviour) or "en" for hardcoded replies
_STRINGS = {
    "fa": {
        "start": "سلام 👋 بریج وصله، پیام بده.",
        "cancelled": "کنسل شد ✅ ({n} درخواست)", "queue_empty": "صف خالیه ✅",
        "status": "بریج سالمه ✅ صف: {q}",
        "fresh_fail": "منبع {cmd} الان جواب نداد؛ لیست قدیمی هم نگه نمی‌دارم. کمی بعد دوباره {cmd} بزن.",
        "fresh_wait": "همین الان {cmd} گرفته شد؛ چند ثانیه صبر کن و دوباره بزن.",
        "no_logs": "# 📜 لاگ بریج\n\n> لاگی پیدا نشد.", "logs_title": "# 📜 لاگ بریج",
        "rich_hint": "متن را بعد از /rich بفرست، یا روی یک پیام ریپلای کن و /rich بزن.",
    },
    "en": {
        "start": "Hi 👋 Bridge is connected, send a message.",
        "cancelled": "Cancelled ✅ ({n} requests)", "queue_empty": "Queue is empty ✅",
        "status": "Bridge healthy ✅ queue: {q}",
        "fresh_fail": "The {cmd} source did not answer; no stale list is kept. Try {cmd} again shortly.",
        "fresh_wait": "{cmd} was just fetched; wait a few seconds and try again.",
        "no_logs": "# 📜 Bridge logs\n\n> No log found.", "logs_title": "# 📜 Bridge logs",
        "rich_hint": "Send text after /rich, or reply to a message with /rich.",
    },
}


def _t(key, **kw):
    lang = CFG.get("language") if CFG.get("language") in _STRINGS else "fa"
    return _STRINGS[lang][key].format(**kw)


_fresh_lock = threading.Lock()
_fresh_last = {}       # cmd -> monotonic time of last fetch start
_fresh_inflight = set()
_fresh_sem = threading.BoundedSemaphore(2)
_FRESH_COOLDOWN = 30


def _fresh_gate(cmd):
    """30s per-command cooldown + single-flight. True if this tap may fetch."""
    with _fresh_lock:
        now = time.monotonic()
        if cmd in _fresh_inflight or now - _fresh_last.get(cmd, 0) < _FRESH_COOLDOWN:
            return False
        _fresh_inflight.add(cmd)
        _fresh_last[cmd] = now
        return True


def _send_fresh_command(cmd, chat_id, thread, message_id, generation=0):
    """Short-lived thread: fetch fresh, reply Rich, then die. No cache.
    Bounded by semaphore; suppressed if /cancel ran meanwhile."""
    if not _fresh_sem.acquire(blocking=False):
        with _fresh_lock:
            _fresh_inflight.discard(cmd)
        return
    try:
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
            log(f"{cmd} fresh fetch failed: {scrub(str(exc))[:160]}")
            text = _t("fresh_fail", cmd=cmd)
            rich = False
        with lock:
            cancelled = _fresh_generation.get(chat_id, 0) != generation
        if cancelled:
            log(f"{cmd} reply suppressed by /cancel chat={chat_id}")
            return
        send_text(chat_id, text, thread, message_id, rich=rich)
        log(f"answered {cmd} chat={chat_id}")
    finally:
        with _fresh_lock:
            _fresh_inflight.discard(cmd)
        _fresh_sem.release()


BOT_COMMANDS = CFG["bot_commands"] if isinstance(CFG.get("bot_commands"), list) else []


def register_commands():
    commands = [c for c in BOT_COMMANDS
                if CFG.get("enable_fresh_commands")
                or c.get("command") not in ("vpn", "proxy", "tor")]
    results = []
    for scope in (None, {"type": "all_private_chats"}):
        payload = {"commands": commands}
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
    log(f"registered bot commands {[c.get('command') for c in commands]} "
        f"ok={ok}")
    return results[-1]


QUOTA_INSTRUCTION = CFG["quota_instruction"] if isinstance(CFG.get("quota_instruction"), str) else ""


def _recent_logs_text(limit_lines=30, limit_chars=3400):
    """Bounded, redacted tail of the daemon log for /logs. Deny-by-default:
    token scrub + bearer/credential-URL/secret-assignment/long-blob removal."""
    try:
        lines = LOG_PATH.read_text(
            encoding="utf-8", errors="replace").splitlines()[-limit_lines:]
    except Exception:
        lines = []
    if not lines:
        return _t("no_logs")
    text = scrub("\n".join(lines))
    text = re.sub(r"(?i)\bbearer\s+\S+", "bearer <redacted>", text)
    text = re.sub(r"\b[A-Za-z0-9_\-]{32,}\b", "<redacted>", text)
    text = text.replace(chr(96)*3, chr(39)*3)
    if len(text) > limit_chars:
        text = text[-limit_chars:]
        text = text[text.find("\n") + 1:] if "\n" in text else text
    return f"{_t('logs_title')}\n\n```\n{text}\n```"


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
    # Allowlist: allowed user, and private chat with that user OR an
    # explicitly allowed chat. Empty allowed_chat_ids = private only,
    # never "any group the bot happens to be in".
    if user_id not in ALLOW_USERS:
        return
    if chat_id != user_id and chat_id not in ALLOW_CHATS:
        return
    thread = msg.get("message_thread_id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    has_media = any(k in msg for k in ("photo", "document", "voice", "audio",
                                       "video", "animation", "sticker",
                                       "video_note"))
    # instant_replies win over every hardcoded command (config is explicit).
    instant = INSTANT.get(text) if text in INSTANT else (
        INSTANT.get(cmd) if cmd and text.split()[0].split("@")[0].lower() == cmd
        and len(text.split()) == 1 else None)
    if instant is not None and not has_media:
        send_text(chat_id, instant, thread, msg.get("message_id"))
        history_add("user", text, chat_id, thread)
        history_add("assistant", instant, chat_id, thread)
        return
    if cmd == "/cancel":
        n = cancel_all(chat_id, thread)
        send_text(chat_id, _t("cancelled", n=n) if n else _t("queue_empty"),
                  thread, msg.get("message_id"))
        return
    if cmd == "/start":
        send_text(chat_id, _t("start"), thread)
        return
    if cmd == "/help":
        if CFG.get("language") == "en":
            lines = ["Hi 👋", "Send a message, photo, voice, music, video or file.",
                     "/status bridge status", "/quota quota", "/logs bridge logs",
                     "/cancel cancel the queue",
                     "/rich reformat text as Rich (text after it, or reply)"]
            if CFG.get("enable_fresh_commands"):
                lines += ["/vpn fresh VPN configs", "/proxy fresh Telegram proxies",
                          "/tor fresh Tor bridges (fetched fresh every tap)"]
        else:
            lines = ["سلام 👋", "پیام، عکس، ویس، موزیک، ویدیو و فایل بفرست.",
                     "/status وضعیت بریج", "/quota سهمیه", "/logs لاگ بریج",
                     "/cancel کنسل صف",
                     "/rich متن را بر اساس محتوایش Rich می‌کند (متن بعدش یا ریپلای)"]
            if CFG.get("enable_fresh_commands"):
                lines += ["/vpn کانفیگ تازه VPN", "/proxy پروکسی تازه تلگرام",
                          "/tor بریج تازه تور (هر سه هر بار تازه گرفته می‌شوند)"]
        send_text(chat_id, chr(10).join(lines), thread)
        return
    if cmd == "/status":
        q = len(list((QUEUE / "requests").glob("*.json")))
        send_text(chat_id, _t("status", q=q), thread)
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
            send_text(chat_id, _t("rich_hint"), thread, msg.get("message_id"))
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
        # 30s cooldown + single-flight per command (see _fresh_gate).
        if not _fresh_gate(cmd):
            send_text(chat_id, _t("fresh_wait", cmd=cmd), thread,
                      msg.get("message_id"))
            return
        with lock:
            generation = _fresh_generation.get(chat_id, 0)
        threading.Thread(target=_send_fresh_command,
                         args=(cmd, chat_id, thread, msg.get("message_id"),
                               generation),
                         daemon=True).start()
        return
    rid = str(uuid.uuid4())
    if has_media:
        # Durable placeholder FIRST (offset is acked only after this write),
        # then a bounded download thread updates the same request file.
        # media_pending tells the worker/hook the download is still running.
        if _queue_request(msg, rid, {"kind": "pending", "downloading": True},
                          extra_fields={"media_pending": True}):
            threading.Thread(target=_queue_with_media, args=(msg, rid),
                             daemon=True).start()
        return
    _queue_request(msg, rid, None)


def _queue_with_media(msg, rid):
    """Download (bounded concurrency) and update the placeholder request.
    Never recreates a request that was cancelled/delivered meanwhile."""
    if is_cancelled(rid):
        return
    with _media_sem:
        if is_cancelled(rid):
            return
        try:
            media = download_media(msg, rid)
        except Exception as e:
            media = {"kind": "media", "error": scrub(str(e))[:150]}
    if is_cancelled(rid):
        return
    path = QUEUE / "requests" / f"{rid}.json"
    with lock:
        if is_cancelled(rid) or not path.exists():
            log(f"media update dropped (cancelled/gone) {rid}")
            return
        req = load_json(path, None)
        if not isinstance(req, dict):
            return
        req["media"] = media
        req["media_pending"] = False
        atomic_write(path, req)
    log(f"media ready {rid}")


def _queue_request(msg, rid, media, extra_instruction=None,
                   text_override=None, kind=None, extra_fields=None):
    """Write the request file durably. Returns False if cancelled."""
    if is_cancelled(rid):
        log(f"queue suppressed by /cancel {rid}")
        return False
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
    history_add("user", text or f"[{(media or {}).get('kind', 'media')}]", chat_id, thread)
    send_thinking(rid, chat_id, thread)
    log(f"queued {rid} chat={chat_id}")
    return True


def looks_rich(text):
    return bool(re.search(r"(?m)^#{1,3} |^\|[^\n]+\|\s*$", text or ""))


_MAX_ATTEMPTS = 8


def _validate_delivery(data, label):
    """Schema-check a reply/outbound object. Raises ValueError on poison
    shapes (non-string text, non-list actions/attachments, ...) so the
    caller parks the file instead of crash-looping on it."""
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object")
    if data.get("text") is not None and not isinstance(data["text"], str):
        raise ValueError(f"{label}.text must be a string")
    for key in ("actions", "attachments"):
        v = data.get(key)
        if v is not None and (not isinstance(v, list)
                              or any(not isinstance(x, dict) for x in v)):
            raise ValueError(f"{label}.{key} must be a list of objects")
    for act in data.get("actions") or []:
        if act.get("type") not in ACTION_TYPES:
            raise ValueError(f"unknown action {act.get('type')!r}")
        target = act.get("chat_id")
        if target is not None and not chat_allowed(target):
            raise ValueError(f"action chat {target} not in outbound allowlist")
        fc = act.get("from_chat_id")
        if fc is not None and not chat_allowed(fc):
            raise ValueError(f"action from_chat {fc} not in outbound allowlist")
    for key in ("buttons", "rich_buttons"):
        if data.get(key) is not None and not isinstance(data[key], list):
            raise ValueError(f"{label}.{key} must be a list")
    for key in ("chat_id", "message_thread_id", "reply_to_message_id"):
        v = data.get(key)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool)):
            raise ValueError(f"{label}.{key} must be an integer")
    for att in data.get("attachments") or []:
        if att.get("file_id"):
            continue
        _, err = validate_attachment_path(att.get("file_path") or att.get("path"))
        if err:
            raise ValueError(f"attachment blocked: {err}")


def _delivery_state(data):
    st = data.get("_delivery")
    if not isinstance(st, dict):
        st = {}
        data["_delivery"] = st
    if not isinstance(st.get("attempts"), int) or isinstance(st.get("attempts"), bool):
        st["attempts"] = 0
    if not isinstance(st.get("next_try"), (int, float)):
        st["next_try"] = 0
    if not isinstance(st.get("text_chunks_sent"), int):
        st["text_chunks_sent"] = 0
    for _k in ("attachments_sent", "actions_done"):
        if not isinstance(st.get(_k), list):
            st[_k] = []
    st.setdefault("attempts", 0)
    st.setdefault("next_try", 0)
    st.setdefault("text_sent", False)
    st.setdefault("text_chunks_sent", 0)
    st.setdefault("attachments_sent", [])
    st.setdefault("actions_done", [])
    return st


def _park_failed(path, rid, reason):
    try:
        path.replace(QUEUE / "failed" / path.name)
    except Exception:
        path.unlink(missing_ok=True)
    clear_thinking(rid)
    log(f"parked in failed {path.name}: {scrub(reason)[:200]}")


def _retry_or_park(path, data, st, rid, reason, retry_after=0):
    """Persist attempt count + next-try time in the file itself (survives
    restart, no sleep blocking the loop); park after _MAX_ATTEMPTS."""
    st["attempts"] = int(st.get("attempts") or 0) + 1
    attempts[rid] = st["attempts"]
    if st["attempts"] >= _MAX_ATTEMPTS:
        _park_failed(path, rid, f"{reason} (attempt {st['attempts']})")
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    delay = min(2 ** st["attempts"], 60)
    if retry_after:
        delay = max(delay, min(int(retry_after) + 1, 3600))  # honor 429
    st["next_try"] = time.time() + delay
    try:
        atomic_write(path, data)
    except Exception as e:
        log(f"could not persist delivery state {rid}: {scrub(str(e))[:120]}")
    log(f"delivery failed {rid} attempt {st['attempts']} retry in {delay}s: "
        f"{scrub(reason)[:160]}")
    return False


def _retry_after_of(result):
    try:
        return int((result or {}).get("parameters", {}).get("retry_after") or 0)
    except Exception:
        return 0


def deliver_reply(path):
    rid = path.stem
    if is_cancelled(rid):
        path.unlink(missing_ok=True)
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        clear_thinking(rid)
        log(f"reply suppressed by /cancel {rid}")
        return True
    reply = load_json(path, None)
    req = load_json(QUEUE / "requests" / f"{rid}.json", {})
    if not isinstance(req, dict):
        req = {}
    try:
        _validate_delivery(reply, "reply")
    except ValueError as e:
        _park_failed(path, rid, str(e))
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    chat_id = reply.get("chat_id") if reply.get("chat_id") is not None else req.get("chat_id")
    if not chat_allowed(chat_id):
        _park_failed(path, rid, f"chat {chat_id} not in outbound allowlist")
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    thread = reply.get("message_thread_id", req.get("message_thread_id"))
    reply_to = (reply.get("reply_to_message_id") or reply.get("reply_to")
                or req.get("message_id"))
    text = reply.get("text") or ""
    rich = bool(reply.get("rich")) or looks_rich(text)
    st = _delivery_state(reply)
    if st.get("next_try", 0) > time.time():
        return False  # backing off; other files still deliver
    if text and req.get("kind") == "channel_post":
        log(f"suppressed channel text reply {rid}")
        text = ""
        st["text_sent"] = True
    try:
        if text and not st["text_sent"]:
            progress = {"chunks_sent": int(st.get("text_chunks_sent") or 0)}
            def _save():
                st["text_chunks_sent"] = progress["chunks_sent"]
                atomic_write(path, reply)
            r = send_text(chat_id, text, thread, reply_to, rich=rich,
                          buttons=reply.get("buttons"),
                          rich_buttons=reply.get("rich_buttons"),
                          progress=progress, on_progress=_save)
            if not (r and r.get("ok")):
                return _retry_or_park(path, reply, st, rid,
                                      (r or {}).get("description", "send failed"),
                                      _retry_after_of(r))
            st["text_sent"] = True
            atomic_write(path, reply)
            history_add("assistant", text, chat_id, thread)
        for i, act in enumerate(reply.get("actions") or []):
            if i in st["actions_done"]:
                continue
            if is_cancelled(rid):
                return deliver_reply(path)
            r = do_action(chat_id, thread, req, act)
            if not r.get("ok"):
                return _retry_or_park(path, reply, st, rid,
                                      f"action {act.get('type')}: {r.get('description')}",
                                      _retry_after_of(r))
            st["actions_done"].append(i)
            atomic_write(path, reply)
        for i, att in enumerate(reply.get("attachments") or []):
            if i in st["attachments_sent"]:
                continue
            if is_cancelled(rid):
                return deliver_reply(path)
            if att.get("file_id"):
                r = do_action(chat_id, thread, req,
                              {"type": att.get("type", "document"),
                               "file_id": att["file_id"],
                               "caption": att.get("caption")})
            else:
                r = send_file(chat_id, att.get("type", "document"),
                              att.get("file_path") or att.get("path", ""),
                              att.get("caption"), thread,
                              att.get("caption_parse_mode"))
            if not r.get("ok"):
                return _retry_or_park(path, reply, st, rid,
                                      f"attachment: {r.get('description')}",
                                      _retry_after_of(r))
            st["attachments_sent"].append(i)
            atomic_write(path, reply)
    except Exception as e:  # poison isolation: count it, never escape
        return _retry_or_park(path, reply, st, rid, f"{type(e).__name__}: {e}")
    attempts.pop(rid, None)
    clear_thinking(rid)
    path.unlink(missing_ok=True)
    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
    log(f"delivered reply {rid}")
    return True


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
        if not isinstance(att, dict):
            continue
        att = dict(att)
        att["file_path"] = att.get("file_path") or att.get("path", "")
        out.append(att)
    return out


def deliver_outbound(path):
    rid = path.stem
    if is_cancelled(rid):
        path.unlink(missing_ok=True)
        log(f"outbound suppressed by /cancel {rid}")
        return True
    data = load_json(path, None)
    try:
        _validate_delivery(data, "outbound")
        # top-level file_path is an attachment too: validate it up front
        if isinstance(data, dict) and (data.get("file_path") or data.get("path")):
            _, err = validate_attachment_path(data.get("file_path") or data.get("path"))
            if err:
                raise ValueError(f"attachment blocked: {err}")
    except ValueError as e:
        _park_failed(path, rid, str(e))
        return False
    chat_id = data.get("chat_id")
    if not chat_allowed(chat_id):
        _park_failed(path, rid, f"chat {chat_id} not in outbound allowlist")
        return False
    thread = data.get("message_thread_id")
    st = _delivery_state(data)
    if st.get("next_try", 0) > time.time():
        return False
    try:
        for i, att in enumerate(outbound_attachments(data)):
            if i in st["attachments_sent"]:
                continue
            if is_cancelled(rid):
                return deliver_outbound(path)
            r = send_file(chat_id, att.get("type", "document"),
                          att.get("file_path", ""), att.get("caption"), thread,
                          att.get("caption_parse_mode"))
            if not r.get("ok"):
                return _retry_or_park(path, data, st, rid,
                                      f"attachment: {r.get('description')}",
                                      _retry_after_of(r))
            st["attachments_sent"].append(i)
            atomic_write(path, data)
        for i, act in enumerate(data.get("actions") or []):
            if i in st["actions_done"]:
                continue
            if is_cancelled(rid):
                return deliver_outbound(path)
            r = do_action(chat_id, thread, {}, act)
            if not r.get("ok"):
                return _retry_or_park(path, data, st, rid,
                                      f"action {act.get('type')}: {r.get('description')}",
                                      _retry_after_of(r))
            st["actions_done"].append(i)
            atomic_write(path, data)
        if data.get("text") and not st["text_sent"]:
            rich = bool(data.get("rich")) or looks_rich(data["text"])
            progress = {"chunks_sent": int(st.get("text_chunks_sent") or 0)}
            def _save():
                st["text_chunks_sent"] = progress["chunks_sent"]
                atomic_write(path, data)
            r = send_text(chat_id, data["text"], thread,
                          data.get("reply_to_message_id") or data.get("reply_to"),
                          rich=rich, buttons=data.get("buttons"),
                          rich_buttons=data.get("rich_buttons"),
                          progress=progress, on_progress=_save)
            if not (r and r.get("ok")):
                return _retry_or_park(path, data, st, rid,
                                      (r or {}).get("description", "send failed"),
                                      _retry_after_of(r))
            st["text_sent"] = True
            atomic_write(path, data)
    except Exception as e:
        return _retry_or_park(path, data, st, rid, f"{type(e).__name__}: {e}")
    attempts.pop(rid, None)
    path.unlink(missing_ok=True)
    log(f"delivered outbound {rid}")
    return True


def reply_loop():
    """Poll replies/outbound every 500ms; sweeper for orphans every 15s.
    Per-file isolation: one poison file never blocks the rest."""
    last_sweep = 0
    last_media_cleanup = 0
    while True:
        for p in sorted((QUEUE / "replies").glob("*.json")):
            try:
                deliver_reply(p)
            except Exception as e:
                log(f"deliver_reply error {p.name}: {scrub(str(e))[:160]}")
        for p in sorted((QUEUE / "outbound").glob("*.json")):
            try:
                deliver_outbound(p)
            except Exception as e:
                log(f"deliver_outbound error {p.name}: {scrub(str(e))[:160]}")
        try:
            if time.time() - last_sweep >= 15:
                last_sweep = time.time()
                for rid in list(thinking_map()):
                    if not (QUEUE / "requests" / f"{rid}.json").exists() and \
                       not (QUEUE / "replies" / f"{rid}.json").exists():
                        clear_thinking(rid)
                (BRIDGE / "heartbeat").write_text(str(int(time.time())))
            if time.time() - last_media_cleanup >= 3600:
                last_media_cleanup = time.time()
                cleanup_media(ttl_days=7)
        except Exception as e:
            log(f"reply_loop sweeper error {scrub(str(e))[:160]}")
        time.sleep(0.5)


def queue_generic(kind, user_id, chat_id, thread, text, raw, message_id=None):
    """Queue non-message updates. Both user AND chat must be allowlisted
    (chat may be None only for chat-less kinds like poll_answer)."""
    if user_id not in ALLOW_USERS:
        return False
    if chat_id is not None and not chat_allowed(chat_id):
        log(f"ignored {kind} from non-allowlisted chat {chat_id}")
        return False
    rid = str(uuid.uuid4())
    if is_cancelled(rid):
        return False
    req = {"id": rid, "kind": kind, "chat_id": chat_id,
           "user_id": user_id, "message_id": message_id,
           "message_thread_id": thread, "text": text or "",
           "history": history_tail(chat_id=chat_id, thread=thread),
           "system_prompt": SYSTEM_PROMPT,
           "input_kinds": [kind], "raw": raw, "created_at": now_iso()}
    atomic_write(QUEUE / "requests" / f"{rid}.json", req)
    if chat_id is not None and kind != "channel_post":
        send_thinking(rid, chat_id, thread)
    log(f"queued {kind} {rid}")
    return True


def handle_update(upd):
    if upd.get("message"):
        handle_message(upd["message"]); return
    if upd.get("business_message"):
        handle_message(upd["business_message"]); return
    if upd.get("edited_message") or upd.get("edited_business_message") \
            or upd.get("edited_channel_post"):
        # Edits are ignored (logged), never re-queued: re-queueing duplicates
        # answers and lets a caption-edit workflow retrigger itself in a loop.
        log("ignored edited message/channel post (edits do not retrigger)")
        return
    if upd.get("channel_post"):
        m = upd["channel_post"]
        chat_id = (m.get("chat") or {}).get("id")
        # Optional, disabled by default: queue posts only from channels
        # explicitly listed in channel_post_chat_ids. Text replies to
        # channel_post requests are suppressed in deliver_reply (silent
        # edit/caption workflows); actions still run.
        if chat_id in CHANNEL_CHATS:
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
        if (iq.get("from") or {}).get("id") not in ALLOW_USERS:
            # Inline allowlist: strangers get an empty answer, no echo.
            api("answerInlineQuery", {"inline_query_id": iq["id"],
                                      "cache_time": 0, "results": []},
                timeout=15)
            return
        api("answerInlineQuery", {"inline_query_id": iq["id"], "cache_time": 0,
            "results": [{"type": "article", "id": "1", "title": "Bridge",
                         "input_message_content": {"message_text": iq.get("query") or "…"}}]},
            timeout=15)
        return  # answered inline; queueing would duplicate to private chat
    for kind in ("chosen_inline_result", "poll", "poll_answer",
                 "message_reaction", "message_reaction_count", "chat_member",
                 "my_chat_member", "chat_join_request", "business_connection",
                 "deleted_business_messages", "purchased_paid_media",
                 "chat_boost", "removed_chat_boost"):
        if upd.get(kind) is not None:
            obj = upd[kind] if isinstance(upd[kind], dict) else {}
            user = (obj.get("from") or obj.get("user") or {})
            chat = obj.get("chat") or {}
            if user.get("id") in ALLOW_USERS:
                queue_generic(kind, user.get("id"), chat.get("id"),
                              None, "", obj)
            return


_ALLOWED_UPDATES = ["message", "edited_message", "channel_post",
                    "edited_channel_post", "business_connection",
                    "business_message", "edited_business_message",
                    "deleted_business_messages", "message_reaction",
                    "message_reaction_count", "inline_query",
                    "chosen_inline_result", "callback_query",
                    "purchased_paid_media", "poll", "poll_answer",
                    "my_chat_member", "chat_member", "chat_join_request",
                    "chat_boost", "removed_chat_boost"]


def main():
    validate_config(CFG)  # loud exit on placeholder/malformed config
    try:
        if CONFIG_PATH.exists():
            os.chmod(CONFIG_PATH, 0o600)  # may contain the bot token
    except Exception:
        pass
    _lock_f = open(BRIDGE / "daemon.instance.lock", "w")
    try:
        fcntl.flock(_lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another daemon instance running in this directory; exiting"); return
    # getMe sanity: catch a wrong/revoked token immediately, not via an
    # endless getUpdates retry loop.
    me = api("getMe", {}, timeout=15)
    if me.get("ok"):
        log(f"bot identity ok: @{(me.get('result') or {}).get('username')}")
    elif me.get("error_code") in (401, 404):
        raise SystemExit("FATAL: Telegram rejected the bot token (getMe "
                         f"{me.get('error_code')}). Check TELEGRAM_BOT_TOKEN/config.")
    else:
        log(f"getMe check inconclusive: {me.get('description')}; continuing")
    state = load_json(STATE, None)
    if not isinstance(state, dict) or not isinstance(state.get("offset"), int):
        r = api("getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
        result = r.get("result") or []
        last = result[-1] if result else {}
        offset = (last.get("update_id", 0) + 1) if last else 0
        atomic_write(STATE, {"offset": offset})
        log(f"fresh state, backlog skipped offset={offset}")
    else:
        offset = state["offset"]  # offset=0 is a valid stored offset
    threading.Thread(target=reply_loop, daemon=True).start()
    try:
        register_commands()
    except Exception as e:
        log(f"register commands failed {scrub(str(e))[:160]}")
    log(f"daemon start offset={offset}")
    update_failures = {}  # update_id -> consecutive handle failures
    while True:
        (BRIDGE / "heartbeat").write_text(str(int(time.time())))
        r = api("getUpdates", {"offset": offset, "timeout": 25,
                               "allowed_updates": _ALLOWED_UPDATES},
                timeout=35)
        if not r.get("ok"):
            if r.get("error_code") == 409:
                log("getUpdates 409 Conflict: another process is polling with "
                    "the SAME bot token (second install/checkout?). Stop the "
                    "other instance; this one will keep retrying.")
                time.sleep(30); continue
            log(f"getUpdates error {r.get('description')}")
            retry_after = (r.get("parameters") or {}).get("retry_after") or 0
            time.sleep(min(max(2, retry_after + 1), 60)); continue
        for upd in r.get("result", []):
            uid = upd.get("update_id")
            try:
                handle_update(upd)
            except Exception as e:
                # Do NOT ack: offset stays, Telegram redelivers. After 3
                # failures the update is poison: ack it and move on.
                n = update_failures.get(uid, 0) + 1
                update_failures[uid] = n
                log(f"handle error update={uid} failure {n}: "
                    f"{scrub(str(e))[:200]}")
                if n < 3:
                    time.sleep(1)
                    break
                log(f"poison update {uid} acked after 3 failures")
            # Offset persisted only AFTER the update was handled durably
            # (request file on disk / command answered).
            update_failures.pop(uid, None)
            if isinstance(uid, int):
                offset = max(offset, uid + 1)
                atomic_write(STATE, {"offset": offset})


if __name__ == "__main__":
    main()
