#!/usr/bin/env python3
"""Offline tests: no network, no token. Run: python3 tests/test_offline.py"""
import importlib.util, json, os, pathlib, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parent.parent
os.environ["TELEGRAM_BOT_TOKEN"] = "test-token"
spec = importlib.util.spec_from_file_location("daemon", ROOT / "daemon.py")
d = importlib.util.module_from_spec(spec); spec.loader.exec_module(d)

def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond: sys.exit(1)

# chunking: plain line-boundary, rich fence/table atomicity
check("plain chunk", d._chunk_text("a\n" * 3000, limit=100)[0].count("a") <= 100)
fence = "```\n" + "x\n" * 50 + "```"
chunks = d._chunk_text(fence, limit=3900, rich=True)
check("fence intact", len(chunks) == 1 and chunks[0] == fence)
table = "| A | B |\n|---|---|\n" + "".join(f"| {i} | {'y'*40} |\n" for i in range(200))
chunks = d._chunk_text(table, limit=500, rich=True)
check("table splits with header", len(chunks) > 1 and all(c.startswith("| A | B |") for c in chunks))
check("rich detect", d.looks_rich("# Title\n\n| a |\n|---|") and not d.looks_rich("hello"))
# config defaults + env token
cfg = d.load_config(pathlib.Path(tempfile.mktemp()))
check("config defaults", cfg["bot_token"] == "test-token" and cfg["thinking_text"] == "thinking...")
check("commands generic", [c["command"] for c in cfg["bot_commands"]][:4] == ["start", "help", "status", "quota"])
# outbound attachments: file_path AND attachments[] both honored (regression)
atts = d.outbound_attachments({"file_path": "/a.pdf", "type": "document",
    "attachments": [{"type": "photo", "path": "/b.jpg"}, {"file_path": "/c.mp4"}]})
check("outbound attachments", [a["file_path"] for a in atts] == ["/a.pdf", "/b.jpg", "/c.mp4"])
check("outbound empty", d.outbound_attachments({"text": "hi"}) == [])
# rich buttons markup
m = d.rich_buttons_markup([[{"text": "OK", "callback_data": "ok"}]])
check("rich buttons", "<tg-button" in m and 'callback-data="ok"' in m)
# logs redaction shape
check("redact pattern", "bot<redacted>" in __import__("re").sub(r"bot\d{6,}:[A-Za-z0-9_-]+", "bot<redacted>", "bot123456:ABC-def"))
print("ALL PASS")
