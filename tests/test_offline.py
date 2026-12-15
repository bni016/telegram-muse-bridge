"""Offline tests: no network. Run: python3 tests/test_offline.py"""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
cfg = {"bot_token": "test-token", "allowed_user_ids": [111],
       "allowed_chat_ids": [], "queue_dir": str(tmp / "queue")}
(tmp / "config.json").write_text(json.dumps(cfg))
os.environ["BRIDGE_CONFIG"] = str(tmp / "config.json")
spec = importlib.util.spec_from_file_location(
    "daemon", Path(__file__).parent.parent / "daemon.py")
d = importlib.util.module_from_spec(spec)
# state/history files land next to daemon.py; that is fine for tests
spec.loader.exec_module(d)

calls = []
d.api = lambda method, params=None, timeout=35, files=None: (
    calls.append((method, params)) or {"message_id": 99})
d.api_retry = lambda method, params=None, timeout=35, files=None, tries=3: (
    calls.append((method, params)) or {"message_id": 99})

# rich detection + splitting
assert d.looks_rich("| a | b |\n|---|---|")
assert d.looks_rich("# Title")
assert not d.looks_rich("plain hello")
assert len(d.split_text("x" * 9000)) == 3

# allowlist
assert d.allowed({"from": {"id": 111}, "chat": {"id": 5}})
assert not d.allowed({"from": {"id": 222}, "chat": {"id": 5}})

# message queues a request + thinking; duplicate update ignored
msg = {"chat": {"id": 5}, "from": {"id": 111}, "message_id": 7,
       "text": "hi", "date": 1}
d.handle_message(msg, 1001)
req = d.QUEUE / "requests" / "tg1001.json"
assert req.exists() and json.loads(req.read_text())["text"] == "hi"
d.handle_message(msg, 1001)

# stranger is ignored
d.handle_message({**msg, "from": {"id": 999}}, 1002)
assert not (d.QUEUE / "requests" / "tg1002.json").exists()

# /cancel drops queued work and suppresses the reply
d.handle_message({**msg, "text": "/cancel"}, 1003)
assert not req.exists()
assert "tg1001" in d.STATE.data["cancelled"]

# instant commands do not queue
d.handle_message({**msg, "text": "/status"}, 1004)
assert not (d.QUEUE / "requests" / "tg1004.json").exists()

# atomic write leaves no temp files
d.atomic_json(tmp / "x.json", {"a": 1})
assert json.loads((tmp / "x.json").read_text()) == {"a": 1}
assert not list(tmp.glob(".*.tmp"))

print("all offline tests passed")
