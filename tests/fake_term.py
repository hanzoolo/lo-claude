#!/usr/bin/env python3
"""Stand-in for `foot -- claude …` in the GUI sandbox. Records argv, creates a fake
session file (so the next launch can resume), then waits until told to exit."""
import json
import os
import sys
import time

argv = sys.argv[1:]
log = os.environ["FAKE_TERM_LOG"]
with open(log, "a") as f:
    f.write(json.dumps({"pid": os.getpid(), "argv": argv}) + "\n")
sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else argv[argv.index("--resume") + 1]
proj = os.environ["FAKE_PROJECTS"]
os.makedirs(os.path.join(proj, "sandbox-terminal"), exist_ok=True)
open(os.path.join(proj, "sandbox-terminal", f"{sid}.jsonl"), "a").close()
stop = log + ".stop"
for _ in range(600):
    if os.path.exists(stop):
        os.remove(stop)
        break
    time.sleep(0.1)
