"""Runs `claude -p` for the LibreOffice panel and turns its stream-json output
into simple events. No UNO here, so it can be tested without LibreOffice.

Events passed to on_event(kind, data):
    session  session id (str)            - from the init line; use it to --resume
    text     assistant text (str)
    tool     short tool name (str)       - a tool call started
    tool_error  message (str)            - a tool returned an error
    done     {"text", "turns", "is_error", "duration_ms"}
    error    message (str)               - process or protocol failure
    exit     return code (int)           - always the last event
"""
import json
import os
import shutil
import signal
import subprocess
import threading

TOOL_PREFIX = "mcp__libreoffice__"
HIDDEN_TOOLS = {"ToolSearch"}      # Claude Code's internal tool loader; noise in the panel
DENY = ["Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent"]


def find_claude():
    for cand in (shutil.which("claude"), os.path.expanduser("~/.local/bin/claude"),
                 "/usr/bin/claude", "/usr/local/bin/claude"):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


GROUP_FOR_KIND = {"writer": "writer", "calc": "calc", "impress": "slides", "draw": "slides",
                  "math": "math"}


def load_tools(path, kind=None):
    """tools.txt -> (allowed, risky) bare tool names.
    With `kind`, `allowed` is only [common] + that document type's group."""
    allowed, risky, group = [], [], "common"
    want = None if kind is None else {"common", GROUP_FOR_KIND.get(kind, "")}
    with open(path) as f:
        for line in f:
            s = line.strip()
            if s.startswith("# ["):
                group = s[3:s.index("]")]
            elif s.startswith("#!"):
                risky.append(s[2:].strip())
            elif s and not s.startswith("#") and (want is None or group in want):
                allowed.append(s)
    return allowed, risky


def all_tools(path):
    allowed, risky = load_tools(path)
    return allowed + risky


def short_tool(name):
    return name[len(TOOL_PREFIX):] if name.startswith(TOOL_PREFIX) else name


def _short_error(text):
    """One readable line for the narrow panel (pydantic errors run to many lines)."""
    text = text.replace("Error executing tool ", "")
    first = text.strip().splitlines()[0] if text.strip() else "tool error"
    if "validation error" in first:
        lines = text.strip().splitlines()
        field = lines[1].strip() if len(lines) > 1 else "?"
        first = first.split(" for ")[-1].replace("Arguments", "") + f": bad argument '{field}' (Claude retries)"
    return first[:160]


def parse_line(line):
    """One stream-json line -> list of (kind, data) events."""
    line = line.strip()
    if not line:
        return []
    try:
        msg = json.loads(line)
    except ValueError:
        return []
    t = msg.get("type")
    out = []
    if t == "system" and msg.get("subtype") == "init" and msg.get("session_id"):
        out.append(("session", msg["session_id"]))
    elif t == "assistant":
        for block in (msg.get("message") or {}).get("content") or []:
            if block.get("type") == "text" and block.get("text", "").strip():
                out.append(("text", block["text"].strip()))
            elif block.get("type") == "tool_use" and block.get("name") not in HIDDEN_TOOLS:
                out.append(("tool", short_tool(block.get("name", "?"))))
    elif t == "user":
        for block in (msg.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                content = block.get("content")
                if isinstance(content, list):
                    content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                out.append(("tool_error", _short_error(str(content or "tool error"))))
    elif t == "result":
        out.append(("done", {"text": msg.get("result") or "", "turns": msg.get("num_turns"),
                             "is_error": bool(msg.get("is_error")) or msg.get("subtype") != "success",
                             "duration_ms": msg.get("duration_ms"),
                             "usage": usage_summary(msg.get("usage"))}))
    return out


LEAN_FLAGS = ["--tools", "", "--disable-slash-commands", "--exclude-dynamic-system-prompt-sections"]


def build_command(claude, prompt, mcp_config, allowed, risky, allow_risky=False,
                  session_id=None, system_prompt=None, lean=True, model=None, every_tool=()):
    """Command line for one panel request.

    lean=True replaces Claude Code's coding system prompt with `system_prompt` and drops
    the built-in tools and slash commands: measured 2026-11-15 on the same Writer
    request, context fell from 57k to 41k tokens. Every lo-claude tool not in `allowed`
    (or `risky`, when allowed) is disallowed, so its definition isn't sent either."""
    tools = list(allowed) + (list(risky) if allow_risky else [])
    deny = DENY + [TOOL_PREFIX + t for t in (set(every_tool) | set(risky)) if t not in tools]
    cmd = [claude, "-p", prompt, "--output-format", "stream-json", "--verbose",
           "--mcp-config", mcp_config, "--strict-mcp-config",
           # user settings carry hooks (desktop notifications) meant for terminal sessions
           "--setting-sources", "project,local",
           "--allowedTools", ",".join(TOOL_PREFIX + t for t in tools),
           "--disallowedTools", ",".join(sorted(deny))]
    if lean:
        cmd += LEAN_FLAGS
        if system_prompt:
            cmd += ["--system-prompt", system_prompt]
    elif system_prompt:
        cmd += ["--append-system-prompt", system_prompt]
    if model:
        cmd += ["--model", model]
    if session_id:
        cmd += ["--resume", session_id]
    return cmd


def usage_summary(usage):
    """result.usage -> (new_tokens, cached_tokens, output_tokens)."""
    if not usage:
        return None
    new = (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0)
    return new, usage.get("cache_read_input_tokens") or 0, usage.get("output_tokens") or 0


def fmt_k(n):
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class Run:
    """One request. start() returns at once; events arrive on a background thread."""

    def __init__(self, cmd, cwd, on_event, env=None):
        self.cmd, self.cwd, self.on_event = cmd, cwd, on_event
        self.env = env
        self.proc = None
        self.stopped = False
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self._run, name="lo-claude-run", daemon=True)
        self.thread.start()

    def _emit(self, kind, data):
        try:
            self.on_event(kind, data)
        except Exception:
            pass

    def _run(self):
        code = -1
        try:
            os.makedirs(self.cwd, exist_ok=True)
            self.proc = subprocess.Popen(
                self.cmd, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                start_new_session=True)       # own process group: Stop kills claude + its MCP server
            for line in self.proc.stdout:
                for kind, data in parse_line(line):
                    self._emit(kind, data)
            code = self.proc.wait()
            if code != 0 and not self.stopped:
                err = (self.proc.stderr.read() or "").strip().splitlines()
                self._emit("error", (err[-1] if err else f"claude exited with code {code}")[:400])
        except FileNotFoundError:
            self._emit("error", f"Can't run {self.cmd[0]}")
        except Exception as e:                 # never let the thread die silently
            self._emit("error", f"{e.__class__.__name__}: {e}")
        finally:
            self._emit("exit", code)

    def stop(self):
        self.stopped = True
        p = self.proc
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()
