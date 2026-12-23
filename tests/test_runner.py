#!/usr/bin/env python3
"""Unit tests for the panel's claude runner (no LibreOffice, no real claude)."""
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "extension", "python", "pythonpath"))
import lo_claude_runner as r  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "stream-sample.jsonl")
TOOLS = os.path.join(HERE, "..", "tools.txt")
fails = []


def check(name, cond, detail=""):
    print(("  PASS " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        fails.append(name)


def collect(cmd, cwd, timeout=20, stop_after=None):
    events, done = [], threading.Event()

    def on(kind, data):
        events.append((kind, data))
        if kind == "exit":
            done.set()
    run = r.Run(cmd, cwd, on)
    run.start()
    if stop_after:
        time.sleep(stop_after)
        run.stop()
    done.wait(timeout)
    return events, run


def fake(tmp, body):
    path = os.path.join(tmp, "fake_claude.py")
    with open(path, "w") as f:
        f.write("#!/usr/bin/env python3\nimport json, sys, time, subprocess\n" + textwrap.dedent(body))
    os.chmod(path, 0o755)
    return path


def main():
    print("parse")
    events = [e for line in open(FIXTURE) for e in r.parse_line(line)]
    kinds = [k for k, _ in events]
    check("session first", events[0] == ("session", "00000000-test-session"), events[:1])
    tools = [d for k, d in events if k == "tool"]
    check("tool names shortened, ToolSearch hidden",
          tools == ["new_document", "insert_text", "get_outline"], tools)
    check("final text + done", kinds[-1] == "done" and events[-1][1]["is_error"] is False
          and "run_uno_script" in events[-1][1]["text"], events[-1])
    check("garbage lines ignored", r.parse_line("not json") == [] and r.parse_line("") == [])
    check("tool error surfaced", r.parse_line(
        '{"type":"user","message":{"content":[{"type":"tool_result","is_error":true,'
        '"content":[{"type":"text","text":"No document is open"}]}]}}')
        == [("tool_error", "No document is open")])

    print("command")
    allowed, risky = r.load_tools(TOOLS)
    check("tools.txt: 43 allowed, 6 risky", len(allowed) == 43 and len(risky) == 6, (len(allowed), len(risky)))
    cmd = r.build_command("/x/claude", "hi", "/m.json", allowed, risky, session_id="abc")
    allow = cmd[cmd.index("--allowedTools") + 1].split(",")
    deny = cmd[cmd.index("--disallowedTools") + 1].split(",")
    check("default: risky tools denied, not allowed",
          "mcp__libreoffice__run_uno_script" in deny and "mcp__libreoffice__run_uno_script" not in allow
          and "Bash" in deny and len(allow) == 43)
    check("resume + strict mcp + no user settings",
          cmd[-2:] == ["--resume", "abc"] and "--strict-mcp-config" in cmd
          and cmd[cmd.index("--setting-sources") + 1] == "project,local")
    cmd2 = r.build_command("/x/claude", "hi", "/m.json", allowed, risky, allow_risky=True)
    check("allow_risky moves them to allowed",
          "mcp__libreoffice__save_document" in cmd2[cmd2.index("--allowedTools") + 1]
          and "save_document" not in cmd2[cmd2.index("--disallowedTools") + 1])
    check("find_claude", r.find_claude() is not None)

    print("lean + per-document tools")
    wa, _ = r.load_tools(TOOLS, "writer")
    every = r.all_tools(TOOLS)
    cmd = r.build_command("/x/claude", "hi", "/m.json", wa, risky, system_prompt="SP",
                          every_tool=every, model="haiku")
    allow = cmd[cmd.index("--allowedTools") + 1].split(",")
    deny = cmd[cmd.index("--disallowedTools") + 1].split(",")
    check("writer: 22 tools offered, the others disallowed (not sent)",
          len(allow) == 22 and "mcp__libreoffice__read_range" in deny
          and "mcp__libreoffice__get_formula" in deny and "mcp__libreoffice__get_outline" not in deny,
          (len(allow), len(deny)))
    check("lean flags replace the system prompt",
          cmd[cmd.index("--system-prompt") + 1] == "SP" and "--append-system-prompt" not in cmd
          and cmd[cmd.index("--tools") + 1] == "" and "--disable-slash-commands" in cmd)
    check("--model passed", cmd[cmd.index("--model") + 1] == "haiku")
    full = r.build_command("/x/claude", "hi", "/m.json", wa, risky, system_prompt="SP", lean=False)
    check("lean=False appends instead", "--append-system-prompt" in full and "--tools" not in full)
    sizes = {k: len(r.load_tools(TOOLS, k)[0]) for k in ("writer", "calc", "impress", "draw", "math")}
    check("per-type tool counts", sizes == {"writer": 22, "calc": 17, "impress": 16, "draw": 16, "math": 9}, sizes)
    ev = r.parse_line('{"type":"result","subtype":"success","result":"ok","usage":{"input_tokens":6,'
                      '"cache_creation_input_tokens":1200,"cache_read_input_tokens":14300,"output_tokens":300}}')
    check("usage parsed (new, cached, output)", ev[0][1]["usage"] == (1206, 14300, 300), ev)
    check("token formatting", (r.fmt_k(1506), r.fmt_k(14300), r.fmt_k(950)) == ("1.5k", "14.3k", "950"))

    print("process")
    with tempfile.TemporaryDirectory() as tmp:
        ok = fake(tmp, """
            for line in open(sys.argv[sys.argv.index('--fixture') + 1]):
                print(line, end='', flush=True); time.sleep(0.01)
        """)
        ev, _ = collect([ok, "--fixture", FIXTURE], tmp)
        check("streams events then exit 0", ev[-1] == ("exit", 0) and ev[-2][0] == "done"
              and not any(k == "error" for k, _ in ev), ev[-3:])

        bad = fake(tmp, "sys.stderr.write('Invalid API key\\n'); sys.exit(1)\n")
        ev, _ = collect([bad], tmp)
        check("failure -> error with stderr line", ("error", "Invalid API key") in ev and ev[-1] == ("exit", 1), ev)

        ev, _ = collect([os.path.join(tmp, "missing")], tmp)
        check("missing binary -> error", ev[0][0] == "error" and ev[-1][0] == "exit", ev)

        marker = os.path.join(tmp, "child.pid")
        slow = fake(tmp, f"""
            c = subprocess.Popen(['sleep', '60']); open({marker!r}, 'w').write(str(c.pid))
            print(json.dumps({{"type": "system", "subtype": "init", "session_id": "s1"}}), flush=True)
            time.sleep(60)
        """)
        t0 = time.time()
        ev, run = collect([slow], tmp, stop_after=1.0)
        took = time.time() - t0
        child = int(open(marker).read())
        time.sleep(0.3)
        alive = subprocess.run(["kill", "-0", str(child)], capture_output=True).returncode == 0
        check("stop ends the run quickly, no error event",
              took < 5 and ev[-1][0] == "exit" and not any(k == "error" for k, _ in ev), (took, ev))
        check("stop also kills claude's children (MCP server)", not alive)

    print(f"\n{'all passed' if not fails else str(len(fails)) + ' failed'}")
    return not fails


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
