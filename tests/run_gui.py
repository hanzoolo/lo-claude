#!/usr/bin/env python3
"""GUI sandbox tests for the Claude panel (Stage 2).

Runs a real LibreOffice window on a PRIVATE Xvfb display, with a throwaway
profile, the extension built for pipe 'lo-claude-gui', XDG_DATA_HOME forced into
the sandbox, and WAYLAND_DISPLAY removed + GDK_BACKEND=x11 so nothing can appear
on the user's Wayland desktop. Claude itself is replaced by tests/fake_claude.py
unless --real is given (one real `claude -p` request, uses plan usage).

    python3 tests/run_gui.py [--real] [--keep]     TEST_DIR=... for the sandbox dir
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import uno

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from com.sun.star.beans import NamedValue
from com.sun.star.connection import NoConnectException

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PIPE = "lo-claude-gui"
DISPLAY = ":97"
FAKE = os.path.join(HERE, "fake_claude.py")
fails = []


def check(name, cond, detail=""):
    print(("  PASS " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        fails.append(name)


def wait(pred, timeout=15, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


class GUI:
    def __init__(self, base):
        self.base = base
        self.profile = os.path.join(base, "gui-profile")
        self.xdg = os.path.join(base, "xdg-data")
        self.shots = os.path.join(base, "shots")
        self.procs = []

    def start(self):
        assert not os.path.exists(f"/tmp/.X{DISPLAY[1:]}-lock"), f"display {DISPLAY} is in use"
        for d in (self.xdg, self.shots):
            os.makedirs(d, exist_ok=True)
        shutil.rmtree(self.profile, ignore_errors=True)
        self.procs.append(subprocess.Popen(
            ["Xvfb", DISPLAY, "-screen", "0", "1600x1000x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        oxt = os.path.join(self.base, "lo-claude-gui.oxt")
        subprocess.run([os.path.join(ROOT, "build.sh")], check=True, stdout=subprocess.DEVNULL,
                       env=dict(os.environ, PIPE=PIPE, OUT=oxt))
        subprocess.run(["unopkg", "add", f"-env:UserInstallation=file://{self.profile}", oxt],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "SAL_USE_VCLPLUGIN")}
        self.term_log = os.path.join(self.base, "fake-term.jsonl")
        self.focus_log = os.path.join(self.base, "focus.log")
        self.projects = os.path.join(self.base, "claude-projects")
        env.update(DISPLAY=DISPLAY, GDK_BACKEND="x11", SAL_USE_VCLPLUGIN="gtk3",
                   XDG_DATA_HOME=self.xdg, LO_CLAUDE_TEST="1",
                   LO_CLAUDE_FAKE_CLAUDE=FAKE,                       # panel Send never runs real claude
                   LO_CLAUDE_TERMINAL=f"{sys.executable} {os.path.join(HERE, 'fake_term.py')}",
                   LO_CLAUDE_FOCUS_CMD=f"sh -c 'echo {{pid}} >> {self.focus_log}'",   # never hyprctl
                   LO_CLAUDE_SESSIONS_GLOB=os.path.join(self.projects, "*"),
                   FAKE_TERM_LOG=self.term_log, FAKE_PROJECTS=self.projects,
                   FAKE_ARGV_LOG=os.path.join(self.base, "fake-argv-ui.jsonl"))
        self.env = env
        self.procs.append(subprocess.Popen(
            ["soffice", "--norestore", "--nologo", f"-env:UserInstallation=file://{self.profile}"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        local = uno.getComponentContext()
        resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
        for _ in range(80):
            try:
                self.ctx = resolver.resolve(f"uno:pipe,name={PIPE};urp;StarOffice.ComponentContext")
                break
            except NoConnectException:
                time.sleep(0.5)
        else:
            raise RuntimeError("LibreOffice (GUI sandbox) did not start listening")
        self.desktop = self.create("com.sun.star.frame.Desktop")
        self.hook_svc = self.create("local.lo_claude.TestHook")

    def create(self, name):
        return self.ctx.ServiceManager.createInstanceWithContext(name, self.ctx)

    def hook(self, **kw):
        args = []
        for k, v in kw.items():
            nv = NamedValue()
            nv.Name, nv.Value = k, v
            args.append(nv)
        return json.loads(self.hook_svc.execute(tuple(args)) or "{}")

    def new(self, factory):
        doc = self.desktop.loadComponentFromURL(f"private:factory/{factory}", "_blank", 0, ())
        time.sleep(1.0)
        return doc

    def dispatch(self, doc, url):
        helper = self.create("com.sun.star.frame.DispatchHelper")
        helper.executeDispatch(doc.CurrentController.Frame, url, "", 0, ())

    def shot(self, name):
        path = os.path.join(self.shots, name + ".png")
        subprocess.run(["import", "-display", DISPLAY, "-window", "root", path],
                       stderr=subprocess.DEVNULL)
        return path

    def stop(self):
        try:
            enum = self.desktop.Components.createEnumeration()
            while enum.hasMoreElements():
                d = enum.nextElement()
                try:
                    d.setModified(False)
                except Exception:
                    pass
            self.desktop.terminate()
        except Exception:
            pass
        time.sleep(1)
        for pid in sandbox_soffice_pids():
            os.kill(pid, 15)
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()


def sandbox_soffice_pids():
    """soffice.bin gets its arguments over a pipe, so match the sandbox by environment."""
    out = []
    for pid in subprocess.run(["pgrep", "-x", "soffice.bin"], capture_output=True, text=True).stdout.split():
        try:
            env = open(f"/proc/{pid}/environ", "rb").read().split(b"\0")
        except OSError:
            continue
        if b"LO_CLAUDE_TEST=1" in env and f"DISPLAY={DISPLAY}".encode() in env:
            out.append(int(pid))
    return out


def find_icon(png, region=(0, 40, 600, 140)):
    """Screen position of the Claude button's icon: its orange (#C8643B) pixels."""
    x0, y0, w, h = region[0], region[1], region[2], region[3]
    txt = subprocess.run(["magick", png, "-crop", f"{w}x{h}+{x0}+{y0}", "+repage", "txt:-"],
                         capture_output=True, text=True).stdout
    pts = []
    for line in txt.splitlines()[1:]:
        try:
            xy, rest = line.split(":", 1)
            hexcol = rest.split("#")[1][:6]
        except (ValueError, IndexError):
            continue
        r, g, b = int(hexcol[0:2], 16), int(hexcol[2:4], 16), int(hexcol[4:6], 16)
        if abs(r - 0xC8) < 18 and abs(g - 0x64) < 18 and abs(b - 0x3B) < 18:
            x, y = map(int, xy.split(","))
            pts.append((x + x0, y + y0))
    if len(pts) < 20:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), (min(ys) + max(ys)) // 2


def lines(path):
    return [json.loads(x) for x in open(path)] if os.path.exists(path) else []


def conv(gui, doc):
    return gui.hook(action="state").get(str(doc.RuntimeUID))


def accessible_names(acc, depth=0, max_depth=6, out=None):
    out = [] if out is None else out
    if acc is None or depth > max_depth:
        return out
    try:
        ctx = acc.getAccessibleContext()
        out.append((depth, ctx.getAccessibleRole(), ctx.getAccessibleName()))
        for i in range(min(ctx.getAccessibleChildCount(), 60)):
            accessible_names(ctx.getAccessibleChild(i), depth + 1, max_depth, out)
    except Exception:
        pass
    return out


def shade(png, x, y, w=60, h=24):
    """Mean brightness (0-1) of a screenshot region: the Claude button is darker while pressed."""
    out = subprocess.run(["magick", png, "-crop", f"{w}x{h}+{x}+{y}", "+repage", "-colorspace", "Gray",
                          "-format", "%[fx:mean]", "info:"], capture_output=True, text=True).stdout
    return float(out or 1)

def main(real=False, keep=False):
    base = os.environ.get("TEST_DIR") or tempfile.mkdtemp(prefix="lo-claude-gui-")
    print(f"sandbox: {base}")
    gui = GUI(base)
    gui.start()
    argv_log = os.path.join(base, "fake-argv.jsonl")
    fake_env = json.dumps({"FAKE_ARGV_LOG": argv_log})
    try:
        print("writer: open panel, run, threading")
        w = gui.new("swriter")
        check("no panel before opening", conv(gui, w) is None)
        gui.dispatch(w, "vnd.lo-claude:toggle")            # = the Claude toolbar button
        st = wait(lambda: conv(gui, w))
        check("toolbar command opens the Claude deck", st and st["views"] == 1, st)
        check("panel knows it's Writer", st and st["kind"] == "writer", st)
        check("empty conversation shows the hint", st and st["logs"][0].startswith("Ask Claude to read or edit"),
              st and st["logs"])
        gui.shot("writer-panel")

        w.Text.setString("Original text.")
        sd = w.createSearchDescriptor()
        sd.SearchString = "Original"
        w.CurrentController.select(w.findFirst(sd))
        uid = str(w.RuntimeUID)
        gui.hook(action="send", doc=uid, text="Make three edits", claude=FAKE, env=fake_env)
        pings = []
        for _ in range(6):                                   # main thread must keep answering
            gui.hook(action="ping")
            time.sleep(0.3)
        st = wait(lambda: (s := conv(gui, w)) and not s["running"] and "Done" in s["status"] and s, 20)
        check("run finished", st and "Done · 3 steps" in st["status"], st and st["status"])
        check("document edited by a separate process during the run (no deadlock)",
              w.Text.getString().count("[fake edit") == 3, w.Text.getString())
        pings = gui.hook(action="state")["_pings"]
        check("main thread stayed responsive (6 pings, each < 1 s)",
              len(pings) >= 6 and max(pings) < 1.0, pings)
        check("transcript shows request, tools, reply",
              st and st["lines"][0].startswith("You: Make three edits  [+ selection]")
              and st["lines"].count("   ⚙ insert_text") == 3 and st["lines"][-1] == "Claude: Made 3 edits.",
              st and st["lines"])
        check("hint replaced by the conversation", st and st["logs"][0].startswith("You: Make three edits"))
        check("session id captured", st and st["session"] == "fake-session")
        args = [json.loads(line) for line in open(argv_log)]
        prompt = args[0][args[0].index("-p") + 1]
        check("selection sent with the prompt", "Selected text:\n<<<\nOriginal\n>>>" in prompt, prompt)
        check("no --resume on first request", "--resume" not in args[0])
        gui.shot("writer-after-run")

        gui.hook(action="send", doc=uid, text="Again", claude=FAKE, env=fake_env)
        wait(lambda: sum(1 for _ in open(argv_log)) >= 2, 10)
        wait(lambda: (s := conv(gui, w)) and not s["running"] and s["lines"][-1] == "Claude: Made 3 edits."
             and s["lines"].count("You: Again  [+ selection]") == 1, 20)
        args = [json.loads(line) for line in open(argv_log)]
        check("follow-up resumes the session", args[-1][-2:] == ["--resume", "fake-session"], args[-1][-4:])

        slow_env = json.dumps({"FAKE_ARGV_LOG": argv_log, "FAKE_MODE": "slow"})
        gui.hook(action="send", doc=uid, text="Take forever", claude=FAKE, env=slow_env)
        st = wait(lambda: (s := conv(gui, w)) and s["running"] and s["send_labels"] == ["Stop"] and s, 5)
        check("Send becomes Stop while Claude works", bool(st), conv(gui, w))
        gui.shot("writer-running")
        t0 = time.time()
        gui.hook(action="click", doc=uid, command="sendstop")
        st = wait(lambda: (s := conv(gui, w)) and not s["running"] and s, 10)
        check("Stop ends a run quickly", st and "Stopped" in st["status"] and time.time() - t0 < 5,
              st and st["status"])
        check("and the button is Send again", st and st["send_labels"] == ["Send"], st and st["send_labels"])

        gui.hook(action="send", doc=uid, text="Fail please", claude=FAKE,
                 env=json.dumps({"FAKE_MODE": "fail"}))
        st = wait(lambda: (s := conv(gui, w)) and not s["running"] and "Failed" in s["status"] and s, 10)
        check("failure shown in the panel", st and "⚠ fake failure for the test" in st["lines"], st and st["lines"][-3:])

        gui.hook(action="menu", doc=uid, item=20)            # ⋯ ▸ New chat
        st = wait(lambda: (s := conv(gui, w)) and s["session"] is None and s, 5)
        check("⋯ New chat forgets the session", st and st["lines"] == [], st)

        gui.dispatch(w, "vnd.lo-claude:toggle")             # = toolbar button: closes it
        closed = wait(lambda: conv(gui, w)["visible"] == 0, 3)
        gui.dispatch(w, "vnd.lo-claude:toggle")             # and opens it again
        st = wait(lambda: (s := conv(gui, w)) and s["visible"] >= 1 and s, 3)
        check("toolbar command toggles the panel", bool(closed) and bool(st), conv(gui, w))
        check("conversation survives closing/reopening the panel", st and st["status"] == "New conversation", st)

        print("writer: real keyboard/mouse on the private display")
        from xinput import Input
        xi = Input(DISPLAY)
        vis = lambda: conv(gui, w)["visible"]  # noqa: E731
        xi.click(600, 700)                                   # focus the document body
        before = vis()
        xi.key("Control_L", "Alt_L", "space")
        wait(lambda: vis() != before, 3)
        toggled_off = vis()
        xi.key("Control_L", "Alt_L", "space")
        wait(lambda: vis() != toggled_off, 3)
        check("Ctrl+Alt+Space toggles the panel", before >= 1 and toggled_off == 0 and vis() >= 1,
              (before, toggled_off, vis()))
        xi.key("Alt_L", "t")
        time.sleep(0.6)
        gui.shot("tools-menu")
        xi.key("Escape")
        n_term = len(lines(gui.term_log))
        xi.key("Control_L", "Alt_L", "Shift_L", "space")     # the old terminal shortcut is gone
        time.sleep(1.0)
        check("Ctrl+Alt+Shift+Space no longer opens a terminal", len(lines(gui.term_log)) == n_term)
        gui.dispatch(w, ".uno:SelectAll")
        sd = w.createSearchDescriptor()
        sd.SearchString = "Original"
        w.CurrentController.select(w.findFirst(sd))
        calls0 = gui.hook(action="state")["_menu_calls"]
        xi.click(268, 284, button=3)                         # right-click the selected word
        time.sleep(0.6)
        gui.shot("context-menu")
        check("exactly one 'Ask Claude' entry per right-click",
              gui.hook(action="state")["_menu_calls"] - calls0 == 1,
              gui.hook(action="state")["_menu_calls"] - calls0)
        xi.key("Down")
        xi.key("Return")
        log = os.path.join(gui.xdg, "lo-claude", "panel.log")
        check("no errors logged by the panel", not os.path.exists(log) or "Traceback" not in open(log).read())
        st = wait(lambda: (s := conv(gui, w)) and "About my selection: " in s["prompts"] and s, 4)
        check("right-click ▸ Ask Claude about this primes the panel (and keeps it open)",
              st and st["visible"] >= 1, conv(gui, w))
        lm = w.CurrentController.Frame.LayoutManager
        tb = "private:resource/toolbar/addon_local.lo-claude.toolbar"
        check("Claude toolbar docked and visible", lm.isElementVisible(tb) and not lm.isElementFloating(tb),
              (lm.isElementVisible(tb), lm.isElementFloating(tb)))

        print("writer: the Claude button")
        pos = lm.getElementPos(tb)
        check("button is first on the top toolbar row", (pos.X, pos.Y) == (0, 0), (pos.X, pos.Y))
        icon = find_icon(gui.shot("button"))
        check("button icon found on screen", icon is not None, icon)
        ix, iy = icon
        start = vis()
        xi.click(ix + 22, iy)                                # the "Claude" label part
        wait(lambda: vis() != start, 3)
        once = vis()
        time.sleep(0.3)
        shots = {bool(once): gui.shot("button-" + ("pressed" if once else "released"))}
        xi.click(ix + 22, iy)
        wait(lambda: vis() != once, 3)
        time.sleep(0.3)
        shots[bool(vis())] = gui.shot("button-" + ("pressed" if vis() else "released"))
        check("clicking the button toggles the panel", once != start and vis() == start, (start, once, vis()))
        dark = {k: shade(v, ix - 4, iy - 12) for k, v in shots.items()}
        check("button looks pressed while the panel is open (darker)",
              len(dark) == 2 and dark[True] < dark[False] - 0.02, dark)
        if not vis():
            xi.click(ix + 22, iy)
            wait(lambda: vis(), 3)

        print("writer: Claude Code ↗ (terminal)")
        gui.hook(action="click", doc=uid, command="terminal")   # the panel's header button
        launched = wait(lambda: len(lines(gui.term_log)) == n_term + 1, 5)
        first = lines(gui.term_log)[-1]["argv"] if launched else []
        sid = first[first.index("--session-id") + 1] if "--session-id" in first else None
        prompt = first[first.index("--append-system-prompt") + 1] if "--append-system-prompt" in first else ""
        check("Claude Code ↗ launches claude for this document",
              sid and f"document id '{uid}'" in prompt and "LibreOffice: " in " ".join(first), first)
        pid = lines(gui.term_log)[-1]["pid"] if launched else -1
        gui.hook(action="click", doc=uid, command="terminal")
        focused = wait(lambda: os.path.exists(gui.focus_log) and str(pid) in open(gui.focus_log).read(), 4)
        check("a second click focuses the running terminal instead of a 2nd one",
              focused and len(lines(gui.term_log)) == n_term + 1, (focused, len(lines(gui.term_log))))
        open(gui.term_log + ".stop", "w").close()            # the user closes the terminal
        wait(lambda: not any(gui.hook(action="state")["_terminals"].values()), 5)
        gui.hook(action="click", doc=uid, command="terminal")
        wait(lambda: len(lines(gui.term_log)) == n_term + 2, 5)
        again = lines(gui.term_log)[-1]["argv"]
        check("reopening resumes the same conversation", again[-2:] == ["--resume", sid], again[-4:])
        open(gui.term_log + ".stop", "w").close()

        print("writer: quick actions, ⋯ menu, lean requests")
        ui_log = os.path.join(gui.base, "fake-argv-ui.jsonl")
        n_ui = len(lines(ui_log))
        gui.hook(action="click", doc=uid, command="quick2")  # Rewrite…: needs input, only fills
        st = wait(lambda: (s := conv(gui, w)) and s["prompts"][0].startswith("Rewrite the selected") and s, 4)
        time.sleep(0.5)
        check("a '…' quick action only fills the prompt", bool(st) and len(lines(ui_log)) == n_ui
              and not conv(gui, w)["running"], (st and st["prompts"], len(lines(ui_log)) - n_ui))
        gui.hook(action="click", doc=uid, command="quick0")  # Proofread: sends right away
        wait(lambda: len(lines(ui_log)) > n_ui, 6)
        st = wait(lambda: (s := conv(gui, w)) and not s["running"] and "Done" in s["status"] and s, 15)
        argv = lines(ui_log)[-1] if len(lines(ui_log)) > n_ui else []
        check("a plain quick action sends immediately",
              "-p" in argv and argv[argv.index("-p") + 1].startswith("Proofread the selected text"), argv[:4])
        check("transcript shows the action's name, not its whole prompt",
              st and "You: Proofread  [+ selection]" in st["lines"], st and st["lines"][-6:])

        gui.hook(action="menu", doc=uid, item=3)             # ⋯ ▸ Model: Haiku
        gui.hook(action="menu", doc=uid, item=10)            # ⋯ ▸ Allow save & scripts (next request)
        st = wait(lambda: (s := conv(gui, w)) and s["model"] == 2 and s["risky_armed"] and s, 4)
        st = wait(lambda: (s := conv(gui, w)) and "Next request may save" in s["status_labels"][0] and s, 4)
        check("⋯ menu: model and one-shot permission shown in the status line",
              st and "Haiku" in st["status_labels"][0], st and st["status_labels"])
        gui.shot("writer-armed")
        gui.hook(action="ui", doc=uid, prompt="Tidy this up")
        wait(lambda: (s := conv(gui, w)) and s["prompts"] == ["Tidy this up"], 4)
        n_ui = len(lines(ui_log))
        gui.hook(action="click", doc=uid, command="sendstop")
        wait(lambda: len(lines(ui_log)) > n_ui, 6)
        st = wait(lambda: (s := conv(gui, w)) and not s["running"] and "Done" in s["status"] and s, 15)
        argv = lines(ui_log)[-1] if lines(ui_log) else []
        allowed = argv[argv.index("--allowedTools") + 1].split(",") if "--allowedTools" in argv else []
        denied = argv[argv.index("--disallowedTools") + 1].split(",") if "--disallowedTools" in argv else []
        check("Send uses the chosen model (Haiku)", argv[argv.index("--model") + 1] == "haiku" if "--model" in argv else False, argv[-6:])
        check("armed request may save", "mcp__libreoffice__save_document" in allowed, allowed[-8:])
        check("permission switches itself off afterwards", st and not st["risky_armed"], st)
        check("lean: own system prompt, no built-in tools, no slash commands",
              "--system-prompt" in argv and argv[argv.index("--tools") + 1] == "" and "--disable-slash-commands" in argv)
        check("status tooltip shows tokens used", st and "1.5k new + 14.3k cached" in st["status_tip"],
              st and st["status_tip"])
        gui.hook(action="ui", doc=uid, prompt="Once more")
        wait(lambda: (s := conv(gui, w)) and s["prompts"] == ["Once more"], 4)
        n_ui = len(lines(ui_log))
        gui.hook(action="click", doc=uid, command="sendstop")
        wait(lambda: len(lines(ui_log)) > n_ui, 6)
        wait(lambda: (s := conv(gui, w)) and not s["running"] and s, 15)
        argv = lines(ui_log)[-1] if lines(ui_log) else []
        allowed = argv[argv.index("--allowedTools") + 1].split(",") if "--allowedTools" in argv else []
        denied = argv[argv.index("--disallowedTools") + 1].split(",") if "--disallowedTools" in argv else []
        check("next request can't save again",
              "mcp__libreoffice__save_document" not in allowed and "mcp__libreoffice__save_document" in denied)
        check("only Writer + common tools offered (Calc/slide/Math tools withheld)",
              "mcp__libreoffice__get_outline" in allowed and "mcp__libreoffice__read_range" not in allowed
              and "mcp__libreoffice__read_range" in denied and len(allowed) == 22, (len(allowed), allowed[:4]))
        gui.hook(action="menu", doc=uid, item=1)             # back to the default model

        gui.hook(action="click", doc=uid, command="more")    # the real ⋯ popup
        time.sleep(0.8)
        gui.shot("more-menu")
        xi.key("Escape")
        time.sleep(0.3)
        check("⋯ popup closes and the panel still answers", conv(gui, w) is not None)
        xi.close()

        print("start center: shortcuts without a document")
        empty = gui.desktop.findFrame("_blank", 0)          # a window with no document in it
        time.sleep(1.0)
        start_frames = [empty] if empty is not None else []
        n_term = len(lines(gui.term_log))
        helper = gui.create("com.sun.star.frame.DispatchHelper")
        for f in start_frames:
            for cmd in ("vnd.lo-claude:toggle", "vnd.lo-claude:terminal", "vnd.lo-claude:ask"):
                helper.executeDispatch(f, cmd, "", 0, ())
        time.sleep(1.0)
        check("document-less window created", bool(start_frames))
        check("commands in the Start Center do nothing and log no error",
              len(lines(gui.term_log)) == n_term and (not os.path.exists(log) or "Traceback" not in open(log).read()),
              open(log).read()[-600:] if os.path.exists(log) else "")
        for f in start_frames:
            f.close(True)

        if real:
            print("writer: one real claude request")
            w.Text.setString("teh quick brown fox jumpd over the lazy dog.")
            gui.hook(action="menu", doc=uid, item=20)        # ⋯ New chat: drop the fake session id
            wait(lambda: conv(gui, w)["session"] is None, 4)
            gui.hook(action="send", doc=uid, claude=shutil.which("claude") or os.path.expanduser("~/.local/bin/claude"),
                     text="Fix the spelling mistakes in the document. Don't change anything else.")
            wait(lambda: conv(gui, w)["running"], 10)        # the last status still says "Done"
            st = wait(lambda: (s := conv(gui, w)) and not s["running"] and s["status"] != "" and
                      ("Done" in s["status"] or "Failed" in s["status"]) and s, 240, 1)
            print("   transcript:", st and st["lines"])
            check("real claude edited the document",
                  w.Text.getString().strip() == "The quick brown fox jumped over the lazy dog."
                  or ("the quick brown fox jumped" in w.Text.getString().lower()), w.Text.getString())
            gui.shot("writer-real")

        print("every module gets the panel")
        for factory, kind in (("scalc", "calc"), ("simpress", "impress"), ("sdraw", "draw"), ("smath", "math")):
            d = gui.new(factory)
            gui.dispatch(d, "vnd.lo-claude:show")
            st = wait(lambda: conv(gui, d), 10)
            check(f"{kind}: panel opens, kind detected", st and st["kind"] == kind and st["views"] >= 1, st)
            lm = d.CurrentController.Frame.LayoutManager
            tb = "private:resource/toolbar/addon_local.lo-claude.toolbar"
            p = lm.getElementPos(tb)
            check(f"{kind}: Claude button first on the top row, visible",
                  lm.isElementVisible(tb) and not lm.isElementFloating(tb) and (p.X, p.Y) == (0, 0),
                  (lm.isElementVisible(tb), (p.X, p.Y)))
            gui.shot(f"{kind}-panel")

    finally:
        if not keep:
            gui.stop()
    print(f"\nshots: {gui.shots}")
    print("all passed" if not fails else f"{len(fails)} failed: {fails}")
    return not fails


def iter_docs(gui):
    enum = gui.desktop.Components.createEnumeration()
    while enum.hasMoreElements():
        yield enum.nextElement()


if __name__ == "__main__":
    sys.exit(0 if main(real="--real" in sys.argv, keep="--keep" in sys.argv) else 1)
