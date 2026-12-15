#!/usr/bin/env python3
"""Generic Telegram <-> agent file-queue bridge daemon.

No AI API is called here. Incoming messages from allowlisted users are
written as JSON files into queue/requests/; an external agent worker
(read hooks/queue-wake.sh + hook-definition.example.json) answers by
writing queue/replies/<id>.json, which this daemon delivers. While idle
only this script polls Telegram: zero agent tokens burn.

Config: config.json next to this file (see config.example.json), or
$BRIDGE_CONFIG. Bot token: $TELEGRAM_BOT_TOKEN or config "bot_token".
Never commit a real token.
"""
import fcntl
import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("BRIDGE_CONFIG", BASE / "config.json"))


def load_config():
    cfg = {}
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg.setdefault("allowed_user_ids", [])
    cfg.setdefault("allowed_chat_ids", [])  # empty = any chat of an allowed user
    cfg.setdefault("queue_dir", str(BASE / "queue"))
    cfg.setdefault("thinking_text", "thinking...")
    cfg.setdefault("history_limit", 8)
    cfg.setdefault("history_char_cap", 1000)
    cfg.setdefault("max_download_mb", 20)
    cfg.setdefault("max_upload_mb", 50)
    cfg.setdefault("bot_token", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg["bot_token"]
    if not token or token.startswith("PUT_"):
        sys.exit("Set TELEGRAM_BOT_TOKEN or config bot_token first.")
    cfg["bot_token"] = token
    return cfg


CFG = load_config()
QUEUE = Path(CFG["queue_dir"])
if not QUEUE.is_absolute():
    QUEUE = BASE / QUEUE
for sub in ("requests", "replies", "claims", "outbound", "failed", "media"):
    (QUEUE / sub).mkdir(parents=True, exist_ok=True)
STATE_PATH = BASE / "state.json"
THINKING_PATH = BASE / "thinking.json"
HISTORY_PATH = BASE / "history.jsonl"
HEARTBEAT_PATH = BASE / "heartbeat"
API = f"https://api.telegram.org/bot{CFG['bot_token']}"
FILE_API = f"https://api.telegram.org/file/bot{CFG['bot_token']}"
_lock = threading.Lock()


def log(msg):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime())} {msg}",
          flush=True)


def atomic_write(path: Path, data: bytes):
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def atomic_json(path: Path, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False).encode())


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


# ---------------------------------------------------------------- state
class State:
    def __init__(self):
        self.data = load_json(STATE_PATH, {})
        self.data.setdefault("offset", 0)
        self.data.setdefault("delivered", [])      # reply ids already sent
        self.data.setdefault("cancelled", [])      # request ids suppressed
        self.data.setdefault("attempts", {})       # poison-update guard
        self.data.setdefault("delivery_attempts", {})

    def save(self):
        with _lock:
            self.data["delivered"] = self.data["delivered"][-500:]
            self.data["cancelled"] = self.data["cancelled"][-500:]
            atomic_json(STATE_PATH, self.data)


STATE = State()
THINKING = load_json(THINKING_PATH, {})  # request_id -> {chat_id, message_id}


def save_thinking():
    with _lock:
        atomic_json(THINKING_PATH, THINKING)


# ---------------------------------------------------------------- api
def api(method, params=None, timeout=35, files=None):
    """Call Bot API. Returns result or raises RuntimeError with description."""
    url = f"{API}/{method}"
    if files:  # multipart upload: files={field: Path}
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in (params or {}).items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{k}"\r\n\r\n{v}\r\n').encode()
        for field, path in files.items():
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", path.name)
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{field}"; filename="{safe}"\r\n'
                     f"Content-Type: {mime}\r\n\r\n").encode()
            body += path.read_bytes() + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        data = urllib.parse.urlencode(
            {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
             for k, v in (params or {}).items()}).encode()
        req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode())
        except Exception:
            raise RuntimeError(f"HTTP {e.code} on {method}")
    if not payload.get("ok"):
        err = RuntimeError(payload.get("description", f"{method} failed"))
        err.retry_after = (payload.get("parameters") or {}).get("retry_after")
        raise err
    return payload.get("result")


def api_retry(method, params=None, timeout=35, files=None, tries=3):
    delay = 1.0
    for i in range(tries):
        try:
            return api(method, params, timeout, files)
        except Exception as e:
            if i == tries - 1:
                raise
            wait = getattr(e, "retry_after", None) or delay
            time.sleep(min(wait, 30))
            delay *= 2


# ---------------------------------------------------------------- helpers
RICH_HINTS = ("```", "\n|", "<details", "<u>", "<sub>", "<sup>", "**",
              "~~", "||", "[^", "<tg-")


def looks_rich(text):
    if not text:
        return False
    if text.lstrip().startswith(("# ", "## ", "> ")):
        return True
    if re.search(r"\[[^\]]+\]\([^)]+\)", text):
        return True
    return any(h in text for h in RICH_HINTS)


def split_text(text, limit=4096):
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts or [""]


def append_history(role, text):
    if not text:
        return
    with _lock:
        with HISTORY_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"role": role, "text": text[:4000]},
                               ensure_ascii=False) + "\n")


def recent_history():
    try:
        lines = HISTORY_PATH.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    out = []
    for line in lines[-CFG["history_limit"]:]:
        try:
            item = json.loads(line)
            item["text"] = item.get("text", "")[:CFG["history_char_cap"]]
            out.append(item)
        except Exception:
            continue
    return out


def allowed(msg):
    user = (msg.get("from") or {}).get("id")
    chat = (msg.get("chat") or {}).get("id")
    if user not in CFG["allowed_user_ids"]:
        return False
    if CFG["allowed_chat_ids"] and chat not in CFG["allowed_chat_ids"]:
        return False
    return True


# ---------------------------------------------------------------- sending
def inline_keyboard(buttons):
    rows = []
    for row in buttons or []:
        out = []
        for b in row:
            btn = {"text": b["text"]}
            if b.get("url"):
                btn["url"] = b["url"]
            elif b.get("copy_text"):
                btn["copy_text"] = {"text": b["copy_text"]}
            else:
                btn["callback_data"] = b.get("callback_data", b["text"])[:64]
            out.append(btn)
        rows.append(out)
    return {"inline_keyboard": rows}


def rich_buttons_markup(buttons):
    rows = []
    for row in buttons or []:
        cells = []
        for b in row:
            style = b.get("style", "primary")
            if b.get("url"):
                cells.append(f'<tg-button style="{style}" url="{b["url"]}">'
                             f'{b["text"]}</tg-button>')
            elif b.get("copy_text"):
                cells.append(f'<tg-button style="{style}" '
                             f'copy-text="{b["copy_text"]}">{b["text"]}</tg-button>')
            else:
                data = b.get("callback_data", b["text"])
                cells.append(f'<tg-button style="{style}" '
                             f'callback-data="{data}">{b["text"]}</tg-button>')
        rows.append("<tg-button-row>" + "".join(cells) + "</tg-button-row>")
    return "\n".join(rows)


def send_text(chat_id, text, reply_to=None, buttons=None, rich_buttons=None,
              rich=False, thread_id=None):
    """Send text; rich markdown via sendRichMessage, plain fallback."""
    base = {"chat_id": chat_id,
            "link_preview_options": {"is_disabled": True}}
    if thread_id:
        base["message_thread_id"] = thread_id
    if reply_to:
        base["reply_parameters"] = {"message_id": reply_to,
                                    "allow_sending_without_reply": True}
    if rich or looks_rich(text):
        body = text
        if rich_buttons:
            body = body + "\n\n" + rich_buttons_markup(rich_buttons)
        try:
            return api_retry("sendRichMessage",
                             {**base, "rich_message": {"markdown": body}})
        except Exception as e:
            log(f"rich send failed, plain fallback: {e}")
    sent = None
    parts = split_text(text)
    for i, part in enumerate(parts):
        params = {**base, "text": part}
        if i == len(parts) - 1 and (buttons or rich_buttons):
            params["reply_markup"] = inline_keyboard(buttons or rich_buttons)
        sent = api_retry("sendMessage", params)
    return sent


MEDIA_METHODS = {"photo": ("sendPhoto", "photo", 10),
                 "video": ("sendVideo", "video", None),
                 "audio": ("sendAudio", "audio", None),
                 "voice": ("sendVoice", "voice", None),
                 "animation": ("sendAnimation", "animation", None),
                 "document": ("sendDocument", "document", None)}


def send_attachment(chat_id, att, reply_to=None, thread_id=None):
    path = Path(att["path"])
    if not path.is_file():
        raise RuntimeError(f"attachment missing: {path}")
    kind = att.get("type", "document")
    method, field, cap_mb = MEDIA_METHODS.get(kind, MEDIA_METHODS["document"])
    limit = min(cap_mb or CFG["max_upload_mb"], CFG["max_upload_mb"])
    if path.stat().st_size > limit * 1024 * 1024:
        raise RuntimeError(f"attachment over {limit} MB: {path.name}")
    params = {"chat_id": chat_id}
    if att.get("caption"):
        params["caption"] = att["caption"][:1024]
    if thread_id:
        params["message_thread_id"] = thread_id
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to,
                                      "allow_sending_without_reply": True}
    return api_retry(method, params, timeout=120, files={field: path})


def deliver(payload):
    """Deliver one reply/outbound payload. Raises on failure."""
    chat_id = payload["chat_id"]
    reply_to = payload.get("reply_to_message_id")
    thread_id = payload.get("message_thread_id")
    if payload.get("reaction") and reply_to:
        api_retry("setMessageReaction",
                  {"chat_id": chat_id, "message_id": reply_to,
                   "reaction": [{"type": "emoji",
                                 "emoji": payload["reaction"]}]})
    text = payload.get("text", "")
    attachments = payload.get("attachments") or []
    if text:
        send_text(chat_id, text, reply_to, payload.get("buttons"),
                  payload.get("rich_buttons"), payload.get("rich", False),
                  thread_id)
    for att in attachments:
        send_attachment(chat_id, att, reply_to, thread_id)
    if payload.get("location"):
        loc = payload["location"]
        api_retry("sendLocation", {"chat_id": chat_id,
                                   "latitude": loc["latitude"],
                                   "longitude": loc["longitude"]})
    if payload.get("poll"):
        p = payload["poll"]
        api_retry("sendPoll", {"chat_id": chat_id, "question": p["question"],
                               "options": p["options"]})


def delete_thinking(request_id):
    info = THINKING.pop(request_id, None)
    if not info:
        return
    save_thinking()
    for _ in range(3):  # deletion must not leave thinking... behind
        try:
            api("deleteMessage", {"chat_id": info["chat_id"],
                                  "message_id": info["message_id"]},
                timeout=10)
            return
        except Exception:
            time.sleep(0.5)


def delivery_loop():
    """Scan replies/ + outbound/ fast; deliver, dedupe, retry, fail safe."""
    while True:
        try:
            for folder in ("replies", "outbound"):
                for path in sorted((QUEUE / folder).glob("*.json")):
                    rid = path.stem
                    if rid in STATE.data["cancelled"]:
                        path.unlink(missing_ok=True)
                        delete_thinking(rid)
                        continue
                    if rid in STATE.data["delivered"]:
                        path.unlink(missing_ok=True)
                        continue
                    payload = load_json(path, None)
                    if payload is None:  # corrupt: park it, never loop
                        os.replace(path, QUEUE / "failed" / path.name)
                        continue
                    try:
                        deliver(payload)
                    except Exception as e:
                        n = STATE.data["delivery_attempts"].get(rid, 0) + 1
                        STATE.data["delivery_attempts"][rid] = n
                        STATE.save()
                        log(f"delivery failed {rid} attempt {n}: {e}")
                        if n >= 5:
                            os.replace(path, QUEUE / "failed" / path.name)
                            delete_thinking(rid)
                        else:
                            time.sleep(min(2 ** n, 15))
                        continue
                    STATE.data["delivered"].append(rid)
                    STATE.data["delivery_attempts"].pop(rid, None)
                    STATE.save()
                    path.unlink(missing_ok=True)
                    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
                    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
                    delete_thinking(rid)
                    if folder == "replies":
                        append_history("assistant", payload.get("text", ""))
                    log(f"delivered {folder} {rid}")
        except Exception as e:
            log(f"delivery loop error: {e}")
        time.sleep(0.05)


# ---------------------------------------------------------------- incoming
def download_file(file_id, name_hint="file"):
    info = api_retry("getFile", {"file_id": file_id})
    size = info.get("file_size", 0)
    if size > CFG["max_download_mb"] * 1024 * 1024:
        return {"error": f"file over {CFG['max_download_mb']} MB bot limit"}
    url = f"{FILE_API}/{info['file_path']}"
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name_hint) or "file"
    dest = QUEUE / "media" / f"{uuid.uuid4().hex[:8]}-{safe}"
    with urllib.request.urlopen(url, timeout=60) as resp:
        atomic_write(dest, resp.read())
    return {"path": str(dest), "size": dest.stat().st_size}


def extract_attachments(msg):
    out = []
    kinds = [("photo", lambda m: m["photo"][-1]["file_id"], "photo.jpg"),
             ("video", lambda m: m["video"]["file_id"], "video.mp4"),
             ("voice", lambda m: m["voice"]["file_id"], "voice.ogg"),
             ("audio", lambda m: m["audio"]["file_id"],
              (msg.get("audio") or {}).get("file_name", "audio.mp3")),
             ("animation", lambda m: m["animation"]["file_id"], "anim.mp4"),
             ("document", lambda m: m["document"]["file_id"],
              (msg.get("document") or {}).get("file_name", "document"))]
    for kind, get_id, name in kinds:
        if msg.get(kind):
            try:
                att = download_file(get_id(msg), name)
            except Exception as e:
                att = {"error": str(e)}
            att["type"] = kind
            out.append(att)
    return out


def cancel_all(chat_id):
    """Hard stop: drop queued requests, suppress in-flight replies."""
    dropped = 0
    for path in (QUEUE / "requests").glob("*.json"):
        STATE.data["cancelled"].append(path.stem)
        path.unlink(missing_ok=True)
        (QUEUE / "claims" / f"{path.stem}.claim").unlink(missing_ok=True)
        delete_thinking(path.stem)
        dropped += 1
    for rid in list(THINKING):
        STATE.data["cancelled"].append(rid)
        delete_thinking(rid)
    STATE.save()
    return dropped


INSTANT = {"/start": "Bridge is running. Send a message.",
           "/help": "Commands: /start /help /status /cancel. "
                    "Any other message goes to the agent."}


def handle_message(msg, update_id, edited=False):
    if not allowed(msg):
        return
    chat_id = msg["chat"]["id"]
    text = msg.get("text") or msg.get("caption") or ""
    command = text.strip().split()[0].lower().split("@")[0] if text.strip() else ""
    bare = len(text.strip().split()) == 1
    if command == "/cancel":  # instant, even with extra words
        dropped = cancel_all(chat_id)
        send_text(chat_id, f"Cancelled. {dropped} queued request(s) dropped.")
        return
    if bare and command in INSTANT:
        send_text(chat_id, INSTANT[command])
        return
    if bare and command == "/status":
        pending = len(list((QUEUE / "requests").glob("*.json")))
        send_text(chat_id, f"Bridge OK. Pending requests: {pending}.")
        return
    rid = f"tg{update_id}"
    if (QUEUE / "requests" / f"{rid}.json").exists():
        return  # duplicate update; already queued
    reply = msg.get("reply_to_message") or {}
    request = {
        "id": rid, "kind": "edited" if edited else "message",
        "chat_id": chat_id, "user_id": (msg.get("from") or {}).get("id"),
        "message_id": msg.get("message_id"),
        "message_thread_id": msg.get("message_thread_id"),
        "text": text, "date": msg.get("date"),
        "reply_to_text": reply.get("text") or reply.get("caption"),
        "forward_origin": msg.get("forward_origin"),
        "attachments": extract_attachments(msg),
        "history": recent_history(),
    }
    atomic_json(QUEUE / "requests" / f"{rid}.json", request)
    append_history("user", text)
    try:  # thinking indicator, deleted after the reply is delivered
        sent = api("sendMessage", {"chat_id": chat_id,
                                   "text": CFG["thinking_text"]}, timeout=10)
        THINKING[rid] = {"chat_id": chat_id, "message_id": sent["message_id"]}
        save_thinking()
    except Exception as e:
        log(f"thinking send failed {rid}: {e}")


def handle_callback(cb):
    msg = cb.get("message") or {}
    if (cb.get("from") or {}).get("id") not in CFG["allowed_user_ids"]:
        return
    try:
        api("answerCallbackQuery", {"callback_query_id": cb["id"]}, timeout=10)
    except Exception:
        pass
    # A button tap becomes a normal request whose text is the callback data.
    fake = {"chat": msg.get("chat", {}), "from": cb.get("from"),
            "message_id": msg.get("message_id"),
            "text": cb.get("data", "")}
    handle_message(fake, f"cb{cb['id']}")


def heartbeat_loop():
    while True:
        atomic_write(HEARTBEAT_PATH, str(int(time.time())).encode())
        time.sleep(5)


def main():
    lock_file = open(BASE / "daemon.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Another daemon instance is already running.")
    (BASE / "daemon.pid").write_text(str(os.getpid()))
    for rid in list(THINKING):  # orphan thinking messages from a crash
        delete_thinking(rid)
    try:
        api_retry("setMyCommands", {"commands": [
            {"command": c, "description": d} for c, d in [
                ("start", "Start"), ("help", "Help"),
                ("status", "Bridge status"), ("cancel", "Cancel work")]]})
    except Exception as e:
        log(f"setMyCommands failed: {e}")
    threading.Thread(target=delivery_loop, daemon=True).start()
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    log("daemon started")
    while True:
        try:
            updates = api("getUpdates",
                          {"offset": STATE.data["offset"], "timeout": 25,
                           "allowed_updates": ["message", "edited_message",
                                               "callback_query"]},
                          timeout=35)
        except Exception as e:
            log(f"poll error: {e}")
            time.sleep(1)
            continue
        # /cancel first in the batch, but ack offsets in original order
        # only after each request file is safely on disk.
        ordered = sorted(updates, key=lambda u: (
            0 if ((u.get("message") or {}).get("text", "")
                  .strip().lower().startswith("/cancel")) else 1,
            u["update_id"]))
        done = set()
        for upd in ordered:
            uid = upd["update_id"]
            try:
                if upd.get("message"):
                    handle_message(upd["message"], uid)
                elif upd.get("edited_message"):
                    handle_message(upd["edited_message"], uid, edited=True)
                elif upd.get("callback_query"):
                    handle_callback(upd["callback_query"])
                done.add(uid)
                STATE.data["attempts"].pop(str(uid), None)
            except Exception as e:
                n = STATE.data["attempts"].get(str(uid), 0) + 1
                STATE.data["attempts"][str(uid)] = n
                log(f"update {uid} failed attempt {n}: {e}")
                if n >= 3:  # poison update: skip instead of wedging forever
                    done.add(uid)
                    STATE.data["attempts"].pop(str(uid), None)
        for upd in sorted(updates, key=lambda u: u["update_id"]):
            if upd["update_id"] in done:
                STATE.data["offset"] = max(STATE.data["offset"],
                                           upd["update_id"] + 1)
            else:
                break
        STATE.save()


if __name__ == "__main__":
    main()
