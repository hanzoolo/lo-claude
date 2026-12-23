#!/usr/bin/env python3
"""Stand-in for `claude -p` in the GUI sandbox tests.

Behaves like a short Claude run: prints stream-json, and edits the target
document from THIS separate process over the UNO pipe, like the real MCP server
does. If the panel blocked LibreOffice's main thread, these calls would hang.

FAKE_MODE=edit (default) | slow (sleeps 60 s; for Stop) | fail
Writes its argv to $FAKE_ARGV_LOG so tests can check --resume / the prompt.
"""
import json
import os
import re
import sys
import time

import uno


def out(obj):
    print(json.dumps(obj), flush=True)


argv = sys.argv[1:]
if os.environ.get("FAKE_ARGV_LOG"):
    with open(os.environ["FAKE_ARGV_LOG"], "a") as f:
        f.write(json.dumps(argv) + "\n")
mode = os.environ.get("FAKE_MODE", "edit")
if mode == "fail":
    sys.stderr.write("fake failure for the test\n")
    sys.exit(3)

out({"type": "system", "subtype": "init", "session_id": "fake-session"})
if mode == "slow":
    time.sleep(60)
    sys.exit(0)

cfg = json.load(open(argv[argv.index("--mcp-config") + 1]))
pipe = cfg["mcpServers"]["libreoffice"]["env"]["LO_PIPE"]
flag = "--system-prompt" if "--system-prompt" in argv else "--append-system-prompt"
system = argv[argv.index(flag) + 1]
doc_id = re.search(r"has id '([^']+)'", system).group(1)

local = uno.getComponentContext()
ctx = local.ServiceManager.createInstanceWithContext(
    "com.sun.star.bridge.UnoUrlResolver", local).resolve(
    f"uno:pipe,name={pipe};urp;StarOffice.ComponentContext")
desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
doc = None
enum = desktop.Components.createEnumeration()
while enum.hasMoreElements():
    d = enum.nextElement()
    if str(getattr(d, "RuntimeUID", "")) == doc_id:
        doc = d

for i in range(3):
    out({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "mcp__libreoffice__insert_text", "input": {}}]}})
    if doc is not None and doc.supportsService("com.sun.star.text.TextDocument"):
        doc.Text.insertString(doc.Text.End, f"[fake edit {i}]", False)
    time.sleep(0.4)
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Made 3 edits."}]}})
out({"type": "result", "subtype": "success", "result": "Made 3 edits.", "num_turns": 4,
     "is_error": False, "duration_ms": 1300,
     "usage": {"input_tokens": 6, "cache_creation_input_tokens": 1200, "cache_read_input_tokens": 14300,
               "output_tokens": 300}})
