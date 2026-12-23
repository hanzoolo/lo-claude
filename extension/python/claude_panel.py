"""Claude panel for LibreOffice: a sidebar deck available in every module.

Pieces:
  PanelFactory     - sidebar asks it for the panel (Factories.xcu / Sidebar.xcu)
  ClaudePanel      - the view: header, quick actions, prompt, transcript
  Conversation     - per-document state (session id, transcript, running request);
                     survives the panel being closed and reopened
  ContextMenu job  - adds "Ask Claude about this" to right-click menus
  TestHook         - lets the sandbox tests drive a panel (only with LO_CLAUDE_TEST=1)

Threading: `claude -p` runs on a background thread (lo_claude_runner). Its events
are queued and handed to LibreOffice's main thread with com.sun.star.awt.AsyncCallback;
nothing touches the UI from the worker thread. The main thread never waits on
claude, which matters because the MCP server calls back into this same LibreOffice.
"""
import glob
import json
import os
import queue
import shlex
import subprocess
import time
import traceback
import uuid

import uno
import unohelper
from com.sun.star.awt import XActionListener, XCallback, XKeyListener, XWindowListener
from com.sun.star.awt.Key import ESCAPE, RETURN
from com.sun.star.awt.KeyModifier import MOD1
from com.sun.star.beans import PropertyValue
from com.sun.star.lang import XComponent, XServiceInfo
from com.sun.star.task import XJob
from com.sun.star.ui import XSidebarPanel, XToolPanel, XUIElement, XUIElementFactory
from com.sun.star.ui.ContextMenuInterceptorAction import CONTINUE_MODIFIED, IGNORED
from com.sun.star.ui import XContextMenuInterceptor
from com.sun.star.document import XDocumentEventListener

import lo_claude_config as config
import lo_claude_runner as runner

POSSIZE = 15
DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
                        "lo-claude")
TEST_MODE = os.environ.get("LO_CLAUDE_TEST") == "1"
DECK_URL = ".uno:SidebarDeck.ClaudeDeck"
ASK_URL = "vnd.lo-claude:ask"
MAX_LINES = 400

KIND_LABEL = {"writer": "Writer", "calc": "Calc", "impress": "Impress", "draw": "Draw",
              "math": "Math", None: "Document"}
KINDS = (("writer", "com.sun.star.text.TextDocument"),
         ("calc", "com.sun.star.sheet.SpreadsheetDocument"),
         ("impress", "com.sun.star.presentation.PresentationDocument"),
         ("draw", "com.sun.star.drawing.DrawingDocument"),
         ("math", "com.sun.star.formula.FormulaProperties"))

QUICK = {
    "writer": [("Proofread", "Proofread the selected text (or the whole document if nothing is selected). "
                "Fix spelling, grammar and punctuation only; keep the meaning and tone."),
               ("Summarise", "Summarise this document in 3-5 bullet points here in the panel. Don't edit it."),
               ("Rewrite…", "Rewrite the selected text to be clearer and more concise. Tone: "),
               ("Headings", "Look at the structure and apply Heading 1/2 styles where sections start.")],
    "calc": [("Explain", "Explain what the selected cells or formulas do, in plain words, here in the panel."),
             ("Clean up", "Clean up the data in the selection: trim spaces, fix obvious "
              "inconsistencies in text case and number formats. Tell me what changed."),
             ("Totals", "Add a totals row below the selected table using formulas."),
             ("Chart", "Make a suitable chart of the selected data, with a title.")],
    "impress": [("From outline…", "Create slides from this outline (one slide per top-level point):\n"),
                ("Notes", "Write short speaker notes for every slide that has none."),
                ("Tighten", "Tighten the bullets on the current slide: shorter, parallel wording.")],
    "draw": [("Describe", "Describe what is on this drawing's pages, here in the panel."),
             ("Label", "Add a short text label to each unlabeled shape on the first page.")],
    "math": [("Write…", "Write this as a LibreOffice Math formula: "),
             ("Explain", "Explain the current formula in plain words, here in the panel.")],
}
QUICK[None] = []
# A quick action whose label ends in "…" needs the user's input: it only fills the prompt.
# Every other one is a complete request and is sent as soon as it is clicked.
MODELS = (("Default", None), ("Sonnet", "sonnet"), ("Haiku", "haiku"))
MODEL_CHOICE = {}          # remembered across panels for this LibreOffice session
HINT = ("Ask Claude to read or edit this document. Edits appear live, one Ctrl+Z each.\n\n"
        "For bigger jobs, use Claude Code ↗ at the top: the full Claude Code in a terminal.")
TERM_TIP = ("Claude Code ↗: the full Claude Code in a terminal beside LibreOffice, with all its "
            "tools and its own conversation for this document")
# ⋯ menu item ids
MENU_MODEL = 1             # + index into MODELS
MENU_RISKY = 10
MENU_NEW = 20


def log(msg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(os.path.join(DATA_DIR, "panel.log"), "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg.rstrip() + "\n")
    except Exception:
        pass


def log_exc(where):
    log(f"{where}:\n{traceback.format_exc()}")


def props(**kw):
    out = []
    for k, v in kw.items():
        p = PropertyValue()
        p.Name, p.Value = k, v
        out.append(p)
    return tuple(out)


def doc_kind(doc):
    for kind, service in KINDS:
        try:
            if doc.supportsService(service):
                return kind
        except Exception:
            pass
    return None


def doc_uid(doc):
    try:
        return str(doc.RuntimeUID)
    except Exception:
        return str(id(doc))


def doc_title(doc):
    try:
        return doc.Title or "Untitled"
    except Exception:
        return "Untitled"


def listener_pipe(ctx):
    """The pipe name from ooSetupConnectionURL (set by Listener.xcu)."""
    try:
        cp = ctx.ServiceManager.createInstanceWithContext(
            "com.sun.star.configuration.ConfigurationProvider", ctx)
        node = cp.createInstanceWithArguments(
            "com.sun.star.configuration.ConfigurationAccess",
            props(nodepath="/org.openoffice.Setup/Office"))
        url = node.getByName("ooSetupConnectionURL") or ""
    except Exception:
        url = ""
    for part in url.split(","):
        part = part.split(";")[0]
        if part.startswith("name="):
            return part[5:]
    return None


def selection_text(doc, limit=4000):
    """A short description of what the user has selected, or None."""
    try:
        kind = doc_kind(doc)
        if kind == "math":
            return f"Current formula: {doc.Formula}" if doc.Formula else None
        sel = doc.CurrentController.getSelection()
        if sel is None:
            return None
        if sel.supportsService("com.sun.star.text.TextRanges"):
            txt = "\n".join(sel.getByIndex(i).getString() for i in range(sel.getCount())).strip()
            return f"Selected text:\n<<<\n{txt[:limit]}\n>>>" if txt else None
        if sel.supportsService("com.sun.star.sheet.SheetCellRange") or \
                sel.supportsService("com.sun.star.sheet.SheetCell"):
            name = sel.AbsoluteName.replace("$", "")
            a = sel.RangeAddress
            n = (a.EndColumn - a.StartColumn + 1) * (a.EndRow - a.StartRow + 1)
            if n == 1 and not sel.getFormula():
                return f"Selected cell: {name} (empty)"
            if n <= 400:
                rows = [" | ".join(str(v) for v in r) for r in sel.FormulaArray]
                return f"Selected range {name}:\n" + "\n".join(rows)[:limit]
            return f"Selected range {name} ({n} cells; read it with read_range)."
        if sel.supportsService("com.sun.star.drawing.Shapes") or \
                sel.supportsService("com.sun.star.drawing.ShapeCollection"):
            texts = []
            for i in range(sel.getCount()):
                s = sel.getByIndex(i)
                texts.append(f"- {s.ShapeType.rsplit('.', 1)[-1]}: {getattr(s, 'String', '')}")
            return "Selected shapes:\n" + "\n".join(texts)[:limit] if texts else None
    except Exception:
        log_exc("selection_text")
    return None


# ---------------------------------------------------------------- main-thread hand-off

class _MainThread(unohelper.Base, XCallback):
    """Runs queued callables on LibreOffice's main thread via AsyncCallback."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.q = queue.Queue()
        self.async_cb = ctx.ServiceManager.createInstanceWithContext("com.sun.star.awt.AsyncCallback", ctx)

    def post(self, fn, *args):
        self.q.put((fn, args))
        self.async_cb.addCallback(self, None)

    def notify(self, _data):
        while True:
            try:
                fn, args = self.q.get_nowait()
            except queue.Empty:
                return
            try:
                fn(*args)
            except Exception:
                log_exc("main-thread callback")


_MAIN = {}


def main_thread(ctx):
    if "m" not in _MAIN:
        _MAIN["m"] = _MainThread(ctx)
    return _MAIN["m"]


# ---------------------------------------------------------------- conversation (per document)

class Conversation:
    def __init__(self, ctx, doc):
        self.ctx, self.doc = ctx, doc
        self.uid = doc_uid(doc)
        self.kind = doc_kind(doc)
        self.session = None
        self.lines = []
        self.status = "Ready · Ctrl+Enter sends"
        self.status_tip = ""            # token use of the last request (status tooltip)
        self.risky_armed = False        # ⋯ ▸ Allow save & scripts: applies to the next request only
        self.run = None
        self.started = 0.0
        self.tools = 0
        self.usage = None
        self.views = []
        self.pending_prompt = None      # set by the right-click entry before the panel exists

    # all methods below run on the main thread
    def add(self, line):
        self.lines.append(line)
        del self.lines[:-MAX_LINES]
        self.refresh()

    def set_status(self, text):
        self.status = text
        self.refresh()

    def refresh(self):
        for v in list(self.views):
            v.render()

    @property
    def running(self):
        return self.run is not None and self.run.running

    def send(self, text, include_selection=True, allow_risky=False, claude=None, env=None, model=None,
             shown=None):
        if self.running:
            self.set_status("Claude is still working · Stop it first")
            return "busy"
        text = (text or "").strip()
        if not text:
            self.set_status("Type a request first.")
            return "empty"
        claude = claude or (TEST_MODE and os.environ.get("LO_CLAUDE_FAKE_CLAUDE")) or runner.find_claude()
        if not claude:
            self.add("⚠ Can't find the claude command (looked on PATH and in ~/.local/bin).")
            return "no-claude"
        pipe = listener_pipe(self.ctx)
        if not pipe:
            self.add("⚠ LibreOffice isn't listening for Claude (lo-claude listener not configured).")
            return "no-pipe"
        sel = selection_text(self.doc) if include_selection else None
        prompt = text + (f"\n\n{sel}" if sel else "")
        title = doc_title(self.doc)
        system = (
            f"You are Claude, a document assistant in a sidebar panel inside LibreOffice "
            f"{KIND_LABEL[self.kind]}. The user's document has id '{self.uid}' and title "
            f"'{title}'. Act on it with the mcp__libreoffice__ tools and pass doc='{self.uid}' "
            "to every call. Be economical: if the user's selection is included below, work from "
            "it instead of re-reading; otherwise read the overview first (get_outline, "
            "get_used_range, list_slides or get_formula) and then only the part you need. Make "
            "focused edits; each edit is one undo step for the user, who watches the document "
            "change live. Reply briefly: the panel is narrow, so use 1-4 short sentences or a "
            "short list, no tables or headings. Don't save, export or close the document unless "
            "asked. If a request needs saving or scripts and those tools are missing, tell the "
            "user to tick 'Allow save & scripts' in the panel.")
        os.makedirs(os.path.join(DATA_DIR, "sessions"), exist_ok=True)
        mcp_path = os.path.join(DATA_DIR, f"mcp-{pipe}.json")
        python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else "python3"
        with open(mcp_path, "w") as f:
            json.dump({"mcpServers": {"libreoffice": {
                "command": python, "args": [config.SERVER], "env": {"LO_PIPE": pipe}}}}, f)
        allow_risky = allow_risky or self.risky_armed
        allowed, risky = runner.load_tools(config.TOOLS, self.kind)
        cmd = runner.build_command(claude, prompt, mcp_path, allowed, risky, allow_risky,
                                   self.session, system, lean=True, model=model,
                                   every_tool=runner.all_tools(config.TOOLS))
        run_env = dict(env or os.environ)
        local_bin = os.path.expanduser("~/.local/bin")
        if local_bin not in run_env.get("PATH", "").split(":"):
            run_env["PATH"] = run_env.get("PATH", "/usr/bin") + ":" + local_bin
        mt = main_thread(self.ctx)
        self.add(f"You: {shown or text}" + ("  [+ selection]" if sel else ""))
        self.tools = 0
        self.usage = None
        self.started = time.time()
        self.run = runner.Run(cmd, os.path.join(DATA_DIR, "sessions"),
                              lambda k, d: mt.post(self.on_event, k, d), env=run_env)
        self.run.start()
        self.risky_armed = False        # one request only
        self.status_tip = ""
        self.set_status("Claude is working… · Esc stops")
        return "started"

    def stop(self):
        if self.running:
            self.run.stop()
            self.set_status("Stopping…")

    def new_chat(self):
        if self.running:
            self.run.stop()
        self.session = None
        self.lines = []
        self.status_tip = ""
        self.set_status("New conversation")

    def on_event(self, kind, data):        # main thread
        if kind == "session":
            self.session = data
        elif kind == "text":
            self.add(f"Claude: {data}")
        elif kind == "tool":
            self.tools += 1
            self.add(f"   ⚙ {data}")
        elif kind == "tool_error":
            self.add(f"   ⚠ {data}")
        elif kind == "error":
            self.add(f"⚠ {data}")
        elif kind == "done":
            self.usage = data.get("usage")
            if data.get("is_error") and data.get("text"):
                self.add(f"⚠ {data['text']}")
        elif kind == "exit":
            secs = time.time() - self.started
            stopped = self.run is not None and self.run.stopped
            self.run = None
            what = "Stopped" if stopped else ("Done" if data == 0 else "Failed")
            status = f"{what} · {self.tools} step{'s' if self.tools != 1 else ''} · {secs:.0f} s"
            if self.usage:
                new, cached, out = self.usage
                self.status_tip = (f"Last request: {runner.fmt_k(new + out)} new + "
                                   f"{runner.fmt_k(cached)} cached tokens")
            self.set_status(status)


CONVERSATIONS = {}


def conversation(ctx, doc):
    uid = doc_uid(doc)
    conv = CONVERSATIONS.get(uid)
    if conv is None:
        conv = CONVERSATIONS[uid] = Conversation(ctx, doc)
    return conv


# ---------------------------------------------------------------- the panel view

class _Listener(unohelper.Base, XActionListener, XKeyListener, XWindowListener):
    def __init__(self, panel):
        self.panel = panel

    def actionPerformed(self, ev):
        try:
            self.panel.on_action(ev.ActionCommand)
        except Exception:
            log_exc("action")

    def keyPressed(self, ev):
        try:
            if ev.KeyCode == RETURN and ev.Modifiers & MOD1:
                self.panel.on_action("send")
            elif ev.KeyCode == ESCAPE:
                self.panel.on_action("stop")
        except Exception:
            log_exc("key")

    def keyReleased(self, ev):
        pass

    def windowResized(self, ev):
        try:
            self.panel.layout()
        except Exception:
            log_exc("resize")

    def windowMoved(self, ev):
        pass

    def windowShown(self, ev):
        pass

    def windowHidden(self, ev):
        pass

    def disposing(self, ev):
        pass


class ClaudePanel(unohelper.Base, XToolPanel, XSidebarPanel, XComponent):
    """Chat-style layout, top to bottom: header (document + Claude Code ↗), conversation,
    quick-action chips, prompt, [Use selection · Send/Stop · ⋯], status line."""

    def __init__(self, ctx, frame, parent):
        self.ctx, self.frame, self.parent = ctx, frame, parent
        self.doc = frame.Controller.Model
        self.conv = conversation(ctx, self.doc)
        self.kind = self.conv.kind
        smgr = ctx.ServiceManager
        self.smgr = smgr
        self.listener = _Listener(self)
        cont = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlContainer", ctx)
        cont.setModel(smgr.createInstanceWithContext("com.sun.star.awt.UnoControlContainerModel", ctx))
        cont.createPeer(parent.getToolkit(), parent)
        self.cont = cont
        self.window = cont.getPeer()
        self.c = {}
        k = KIND_LABEL[self.kind]
        self._add("header", "FixedText", Label=f"● {k} · {doc_title(self.doc)}", FontWeight=150.0,
                  NoLabel=True, HelpText="The document Claude works on")
        self._button("term", "Claude Code ↗", TERM_TIP, "terminal")
        self._add("log", "Edit", MultiLine=True, ReadOnly=True, AutoVScroll=True,
                  HelpText="Conversation with Claude")
        self.quick = QUICK.get(self.kind, [])
        for i, (label, _) in enumerate(self.quick):
            tip = ("Fills in the request for you to finish" if label.endswith("…")
                   else "Sends this request now: " + self.quick[i][1])
            self._button(f"quick{i}", label, tip, f"quick{i}")
        p = self._add("prompt", "Edit", MultiLine=True, AutoVScroll=True,
                      HelpText=f"Ask Claude about this {k} document. Ctrl+Enter sends, Esc stops.")
        p.addKeyListener(self.listener)
        self._add("sel", "CheckBox", Label="Use selection", State=1,
                  HelpText="Send what you have selected along with the request")
        self._button("send", "Send", "Send (Ctrl+Enter) · while Claude works: Stop (Esc)", "sendstop")
        self._button("more", "⋯", "Model, Allow save & scripts, New chat", "more")
        self._add("status", "FixedText", Label="", NoLabel=True, MultiLine=True)
        parent.addWindowListener(self.listener)
        self.conv.views.append(self)
        if self.conv.pending_prompt:
            self.c["prompt"].Model.Text = self.conv.pending_prompt
            self.conv.pending_prompt = None
        self._hint = None
        self.layout()
        self.render()
        self.window.setVisible(True)

    def _add(self, name, kind, **kw):
        model = self.smgr.createInstanceWithContext(f"com.sun.star.awt.UnoControl{kind}Model", self.ctx)
        for key, val in kw.items():
            setattr(model, key, val)
        ctrl = self.smgr.createInstanceWithContext(f"com.sun.star.awt.UnoControl{kind}", self.ctx)
        ctrl.setModel(model)
        self.cont.addControl(name, ctrl)
        self.c[name] = ctrl
        return ctrl

    def _button(self, name, label, tip, command):
        b = self._add(name, "Button", Label=label, HelpText=tip)
        b.setActionCommand(command)
        b.addActionListener(self.listener)
        return b

    # --- layout -----------------------------------------------------------
    def layout(self):
        size = self.parent.getPosSize()
        w, h = max(size.Width, 200), max(size.Height, 380)
        self.cont.setPosSize(0, 0, w, h, POSSIZE)
        pad, gap = 6, 4
        inner = w - 2 * pad
        # header row
        tw = min(118, inner // 2)
        self.c["header"].setPosSize(pad, pad + 5, inner - tw - gap, 18, POSSIZE)
        self.c["term"].setPosSize(pad + inner - tw, pad, tw, 26, POSSIZE)
        top = pad + 26 + gap
        # bottom-up: status, controls row, prompt, chips; the conversation gets the rest
        y = h - pad - 40
        self.c["status"].setPosSize(pad, y, inner, 40, POSSIZE)
        y -= gap + 28
        sw, mw = 72, 34
        self.c["sel"].setPosSize(pad, y + 4, inner - sw - mw - 2 * gap, 20, POSSIZE)
        self.c["send"].setPosSize(pad + inner - sw - mw - gap, y, sw, 28, POSSIZE)
        self.c["more"].setPosSize(pad + inner - mw, y, mw, 28, POSSIZE)
        y -= gap + 56
        self.c["prompt"].setPosSize(pad, y, inner, 56, POSSIZE)
        n = len(self.quick)
        if n:
            cols = n if inner >= 85 * n else max(1, min(n, inner // 100))
            rows = (n + cols - 1) // cols
            bw = (inner - (cols - 1) * gap) // cols
            y -= rows * (24 + gap)
            for i in range(n):
                r, col = divmod(i, cols)
                self.c[f"quick{i}"].setPosSize(pad + col * (bw + gap), y + r * (24 + gap), bw, 24, POSSIZE)
        self.c["log"].setPosSize(pad, top, inner, max(y - gap - top, 60), POSSIZE)

    # --- state -> widgets (main thread) -----------------------------------
    def render(self):
        try:
            hint = not self.conv.lines
            text = HINT if hint else "\n".join(self.conv.lines)
            log_ctrl = self.c["log"]
            if hint != self._hint:
                self._hint = hint
                if hint:
                    log_ctrl.Model.TextColor = 0x808080
                else:
                    log_ctrl.Model.setPropertyToDefault("TextColor")
            if log_ctrl.Model.Text != text:
                log_ctrl.Model.Text = text
                n = 0 if hint else len(text)
                log_ctrl.setSelection(uno.createUnoStruct("com.sun.star.awt.Selection", n, n))
            busy = self.conv.running
            status = self.conv.status
            model = MODELS[MODEL_CHOICE.get("i", 0)][0]
            if model != "Default" and not busy:
                status += f" · {model}"
            if self.conv.risky_armed:
                status += "\n⚠ Next request may save & run scripts"
            st = self.c["status"].Model
            st.Label = status
            st.HelpText = self.conv.status_tip
            send = self.c["send"].Model
            send.Label = "Stop" if busy else "Send"
            for i in range(len(self.quick)):
                self.c[f"quick{i}"].Model.Enabled = not busy
        except Exception:
            log_exc("render")

    def send(self, text, shown=None):
        r = self.conv.send(text, include_selection=bool(self.c["sel"].Model.State),
                           model=MODELS[MODEL_CHOICE.get("i", 0)][1], shown=shown)
        self.conv.refresh()
        return r

    def on_action(self, cmd):
        prompt = self.c["prompt"].Model
        if cmd == "sendstop":
            cmd = "stop" if self.conv.running else "send"
        if cmd == "send":
            if self.send(prompt.Text) == "started":
                prompt.Text = ""
        elif cmd == "stop":
            self.conv.stop()
        elif cmd == "new":
            self.conv.new_chat()
        elif cmd == "terminal":
            launch_terminal(self.ctx, self.frame)
        elif cmd == "more":
            self.show_menu()
        elif cmd.startswith("quick"):
            label, text = self.quick[int(cmd[5:])]
            if label.endswith("…"):
                prompt.Text = text
                self.c["prompt"].setFocus()
                n = len(text)
                self.c["prompt"].setSelection(uno.createUnoStruct("com.sun.star.awt.Selection", n, n))
            else:
                self.send(text, shown=label)

    def show_menu(self):
        """The ⋯ menu: model, one-shot 'Allow save & scripts', New chat."""
        from com.sun.star.awt.MenuItemStyle import CHECKABLE, RADIOCHECK
        menu = self.smgr.createInstanceWithContext("com.sun.star.awt.PopupMenu", self.ctx)
        pos = 0
        current = MODEL_CHOICE.get("i", 0)
        for i, (name, _) in enumerate(MODELS):
            menu.insertItem(MENU_MODEL + i, f"Model: {name}", RADIOCHECK, pos)
            menu.checkItem(MENU_MODEL + i, i == current)
            pos += 1
        menu.insertSeparator(pos)
        pos += 1
        menu.insertItem(MENU_RISKY, "Allow save & scripts (next request)", CHECKABLE, pos)
        menu.checkItem(MENU_RISKY, self.conv.risky_armed)
        menu.setTipHelpText(MENU_RISKY, "Lets the next request save, export, run menu commands and "
                                        "scripts; switches itself off afterwards")
        pos += 1
        menu.insertSeparator(pos)
        pos += 1
        menu.insertItem(MENU_NEW, "New chat", 0, pos)
        r = self.c["more"].getPosSize()
        rect = uno.createUnoStruct("com.sun.star.awt.Rectangle", r.X, r.Y + r.Height, r.Width, 1)
        item = menu.execute(self.window, rect, 0)
        if item:
            self.on_menu(item)

    def on_menu(self, item):
        item = int(item)
        if MENU_MODEL <= item < MENU_MODEL + len(MODELS):
            MODEL_CHOICE["i"] = item - MENU_MODEL
            for c in CONVERSATIONS.values():
                c.refresh()
        elif item == MENU_RISKY:
            self.conv.risky_armed = not self.conv.risky_armed
            self.conv.refresh()
        elif item == MENU_NEW:
            self.conv.new_chat()

    def shown(self):
        return deck_shown(self.frame)

    def prefill(self, text):
        self.c["prompt"].Model.Text = text
        self.c["prompt"].setFocus()

    # --- XToolPanel / XSidebarPanel ---------------------------------------
    def getWindow(self):
        return self.window

    def createAccessible(self, parent):
        return self.window

    def getHeightForWidth(self, width):
        return uno.createUnoStruct("com.sun.star.ui.LayoutSize", 420, -1, 640)

    def getMinimalWidth(self):
        return 220

    # --- XComponent -------------------------------------------------------
    def dispose(self):
        try:
            if self in self.conv.views:
                self.conv.views.remove(self)
            self.parent.removeWindowListener(self.listener)
            self.cont.dispose()
        except Exception:
            log_exc("dispose")

    def addEventListener(self, l):
        pass

    def removeEventListener(self, l):
        pass


class ClaudeUIElement(unohelper.Base, XUIElement, XComponent):
    def __init__(self, ctx, frame, parent, url):
        self.Frame = frame
        self.ResourceURL = url
        self.Type = uno.getConstantByName("com.sun.star.ui.UIElementType.TOOLPANEL")
        self.panel = ClaudePanel(ctx, frame, parent)

    def getRealInterface(self):
        return self.panel

    def dispose(self):
        self.panel.dispose()

    def addEventListener(self, l):
        pass

    def removeEventListener(self, l):
        pass


class PanelFactory(unohelper.Base, XUIElementFactory, XServiceInfo):
    IMPL = "local.lo_claude.PanelFactory"

    def __init__(self, ctx):
        self.ctx = ctx

    def createUIElement(self, url, args):
        try:
            a = {p.Name: p.Value for p in args}
            if not url.endswith("/ClaudePanel"):
                raise ValueError(url)
            return ClaudeUIElement(self.ctx, a["Frame"], a["ParentWindow"], url)
        except Exception:
            log_exc("createUIElement")
            raise

    def getImplementationName(self):
        return self.IMPL

    def supportsService(self, name):
        return name in self.getSupportedServiceNames()

    def getSupportedServiceNames(self):
        return ("com.sun.star.ui.UIElementFactory",)


# ---------------------------------------------------------------- open the deck / ask about selection

def open_deck(ctx, frame):
    helper = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.DispatchHelper", ctx)
    helper.executeDispatch(frame, DECK_URL, "", 0, ())


def deck_shown(frame):
    """True when the Claude deck is the expanded, current deck of this window's sidebar.
    (Collapsing the sidebar makes the deck report inactive; a hidden sidebar has no decks.)"""
    try:
        sb = frame.Controller.getSidebar()
        return bool(sb.isVisible()) and bool(sb.getDecks().getByName("ClaudeDeck").isActive())
    except Exception:
        return False


def show_deck(ctx, frame):
    try:
        sb = frame.Controller.getSidebar()
        if not sb.isVisible():
            sb.setVisible(True)
    except Exception:
        pass
    open_deck(ctx, frame)


def toggle_deck(ctx, frame):
    """Toolbar button / Ctrl+Alt+Space: open the Claude deck, or collapse the sidebar to
    its tab bar if Claude is already showing (the Claude tab stays there to reopen it)."""
    if deck_shown(frame):
        frame.Controller.getSidebar().showDecks(False)
    else:
        show_deck(ctx, frame)


# ---------------------------------------------------------------- Claude Code terminal

TERMINALS = {}             # document key -> Popen of its running terminal
TERM_DIR = os.path.join(DATA_DIR, "terminal")
TERM_STATE = os.path.join(DATA_DIR, "terminals.json")


def _doc_key(doc):
    url = doc.URL or ""
    return url if url else f"unsaved:{doc_uid(doc)}"


def _session_exists(sid):
    pattern = os.environ.get("LO_CLAUDE_SESSIONS_GLOB") or os.path.expanduser("~/.claude/projects/*")
    return bool(glob.glob(os.path.join(pattern, f"{sid}.jsonl")))


def _focus(pid):
    cmd = os.environ.get("LO_CLAUDE_FOCUS_CMD") or "hyprctl dispatch focuswindow pid:{pid}"
    try:
        subprocess.run(shlex.split(cmd.format(pid=pid)), timeout=3,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        log_exc("focus terminal")


def frame_doc(frame):
    """The document shown in a frame, or None (Start Center, a closing window, Basic IDE...)."""
    try:
        doc = frame.Controller.Model if frame is not None and frame.Controller is not None else None
        return doc if doc is not None and doc_kind(doc) else None
    except Exception:
        return None


def report(ctx, frame, msg):
    """Show a problem in this document's panel, opening the panel if it's closed."""
    doc = frame_doc(frame)
    if doc is None:
        log(msg)
        return
    conversation(ctx, doc).add(msg)
    if not deck_shown(frame):
        show_deck(ctx, frame)


def launch_terminal(ctx, frame):
    """Open (or focus) a full Claude Code session in a terminal beside LibreOffice,
    pointed at this document. One resumable conversation per document."""
    try:
        return _launch_terminal(ctx, frame)
    except Exception as e:
        log_exc("launch terminal")
        report(ctx, frame, f"⚠ Couldn't open Claude Code: {e}")
        return "error"


def _launch_terminal(ctx, frame):
    doc = frame_doc(frame)
    if doc is None:
        return "no-document"
    key = _doc_key(doc)
    running = TERMINALS.get(key)
    if running is not None and running.poll() is None:
        _focus(running.pid)
        return "focused"
    claude = runner.find_claude()
    if not claude:
        report(ctx, frame, "⚠ Can't open Claude Code: no claude command on PATH or in ~/.local/bin.")
        return "no-claude"
    os.makedirs(TERM_DIR, exist_ok=True)
    try:
        state = json.load(open(TERM_STATE))
    except Exception:
        state = {}
    sid = state.get(key)
    resume = bool(sid) and _session_exists(sid)
    if not resume:
        sid = str(uuid.uuid4())
    uid, kind, title = doc_uid(doc), doc_kind(doc), doc_title(doc)
    url = doc.URL or ""
    path = uno.fileUrlToSystemPath(url) if url.startswith("file:") else None
    where = f", file {path}" if path else " (not saved yet)"
    prompt = (
        f"This Claude Code session was opened from LibreOffice for the "
        f"{KIND_LABEL[kind]} document '{title}' (document id '{uid}'{where}). Work on that "
        f"document with the mcp__libreoffice__ tools, passing doc='{uid}'. It stays open in "
        "LibreOffice and the user watches your edits appear live; each edit is one Ctrl+Z step, "
        "so there is no need to export, copy or re-open the file. Be economical: read the "
        "overview first (get_outline, get_used_range, list_slides or get_formula), then only "
        "what you need. If the id stops working (LibreOffice was restarted), find the document "
        "with list_documents. Save only when the user asks.")
    args = [claude, "--name", f"LibreOffice: {title}", "--append-system-prompt", prompt]
    args += ["--resume", sid] if resume else ["--session-id", sid]
    term = os.environ.get("LO_CLAUDE_TERMINAL")
    if term:
        cmd = shlex.split(term) + args
    else:
        foot = runner.shutil.which("foot") or "/usr/bin/foot"
        cmd = [foot, "--app-id=lo-claude", f"--title=Claude Code · {title}",
               f"--working-directory={TERM_DIR}", "--"] + args
    env = dict(os.environ)
    local_bin = os.path.expanduser("~/.local/bin")
    if local_bin not in env.get("PATH", "").split(":"):
        env["PATH"] = env.get("PATH", "/usr/bin") + ":" + local_bin
    try:
        TERMINALS[key] = subprocess.Popen(cmd, cwd=TERM_DIR, env=env, start_new_session=True,
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL)
    except Exception as e:
        log_exc("launch terminal")
        report(ctx, frame, f"⚠ Couldn't open the Claude Code terminal: {e}")
        return "error"
    state[key] = sid
    try:
        with open(TERM_STATE, "w") as f:
            json.dump(state, f, indent=1)
    except Exception:
        log_exc("save terminals.json")
    return "resumed" if resume else "started"


def ask_about_selection(ctx, frame):
    """Right-click entry: show the panel (never toggle it closed) with the prompt primed."""
    doc = frame.Controller.Model
    conv = conversation(ctx, doc)
    text = "About my selection: "
    mine = [v for v in conv.views if v.frame == frame]
    if not deck_shown(frame):
        if not mine:
            conv.pending_prompt = text       # picked up when the panel is created
        show_deck(ctx, frame)
        mine = [v for v in conv.views if v.frame == frame]
    for v in mine:
        v.prefill(text)


# ---------------------------------------------------------------- right-click menus

class _MenuInterceptor(unohelper.Base, XContextMenuInterceptor):
    def __init__(self, ctx):
        self.ctx = ctx

    calls = 0

    def notifyContextMenuExecute(self, ev):
        _MenuInterceptor.calls += 1
        try:
            menu = ev.ActionTriggerContainer
            sep = menu.createInstance("com.sun.star.ui.ActionTriggerSeparator")
            item = menu.createInstance("com.sun.star.ui.ActionTrigger")
            # attribute assignment fails on ActionTrigger under pyuno ("value is not interface")
            item.setPropertyValue("Text", "Ask Claude about this…")
            item.setPropertyValue("CommandURL", ASK_URL)
            menu.insertByIndex(0, item)
            menu.insertByIndex(1, sep)
            return CONTINUE_MODIFIED
        except Exception:
            log_exc("context menu")
            return IGNORED


_INTERCEPTED = []      # controllers already hooked; compared by UNO identity (==), since
                       # each pyuno proxy of the same controller has a different id()


def intercept(ctx, controller):
    _INTERCEPTED[:] = [c for c in _INTERCEPTED if _alive(c)]
    if any(c == controller for c in _INTERCEPTED):
        return
    try:
        controller.registerContextMenuInterceptor(_MenuInterceptor(ctx))
        _INTERCEPTED.append(controller)
    except Exception:
        log_exc("registerContextMenuInterceptor")


def _alive(controller):
    try:
        return controller.Frame is not None
    except Exception:
        return False


class _DocEvents(unohelper.Base, XDocumentEventListener):
    def __init__(self, ctx):
        self.ctx = ctx

    def documentEventOccured(self, ev):
        if ev.EventName == "OnViewCreated":
            try:
                ctl = ev.Source.CurrentController
                if ctl is not None and doc_kind(ev.Source):
                    intercept(self.ctx, ctl)
            except Exception:
                log_exc("doc event")

    def disposing(self, ev):
        pass


class StartupJob(unohelper.Base, XJob, XServiceInfo):
    """Runs once at startup (Jobs.xcu): hooks right-click menus of every document view."""
    IMPL = "local.lo_claude.StartupJob"

    def __init__(self, ctx):
        self.ctx = ctx

    def execute(self, args):
        try:
            if "events" not in _MAIN:
                bc = self.ctx.getValueByName(
                    "/singletons/com.sun.star.frame.theGlobalEventBroadcaster")
                listener = _DocEvents(self.ctx)
                bc.addDocumentEventListener(listener)
                _MAIN["events"] = listener
                desktop = self.ctx.ServiceManager.createInstanceWithContext(
                    "com.sun.star.frame.Desktop", self.ctx)
                enum = desktop.Components.createEnumeration()
                while enum.hasMoreElements():
                    d = enum.nextElement()
                    if doc_kind(d) and d.CurrentController is not None:
                        intercept(self.ctx, d.CurrentController)
        except Exception:
            log_exc("startup job")
        return None

    def getImplementationName(self):
        return self.IMPL

    def supportsService(self, name):
        return name in self.getSupportedServiceNames()

    def getSupportedServiceNames(self):
        return ("com.sun.star.task.Job",)


class AskHandler(unohelper.Base, XServiceInfo,
                 uno.getClass("com.sun.star.frame.XDispatchProvider"),
                 uno.getClass("com.sun.star.frame.XDispatch"),
                 uno.getClass("com.sun.star.lang.XInitialization")):
    """Protocol handler. vnd.lo-claude:toggle (toolbar button, Ctrl+Alt+Space) opens/closes the
    Claude deck; :ask (right-click) opens it with the prompt primed for the selection;
    :show always opens it and :terminal opens Claude Code (both kept for scripts and tests).
    Frames without a document (Start Center) are ignored: the shortcut is Global."""
    IMPL = "local.lo_claude.AskHandler"

    def __init__(self, ctx, *args):
        self.ctx = ctx
        self.frame = None
        self.listeners = []

    def initialize(self, args):
        if args:
            self.frame = args[0]

    def queryDispatch(self, url, target, flags):
        return self if url.Protocol == "vnd.lo-claude:" else None

    def queryDispatches(self, requests):
        return tuple(self.queryDispatch(r.FeatureURL, r.FrameName, r.SearchFlags) for r in requests)

    def dispatch(self, url, args):
        try:
            if TEST_MODE:
                log(f"dispatch {url.Complete} {[(p.Name, p.Value) for p in args]}")
            if frame_doc(self.frame) is None:
                return
            path = url.Path
            actions = {"ask": ask_about_selection, "show": show_deck, "toggle": toggle_deck,
                       "terminal": launch_terminal}
            if path in actions:
                actions[path](self.ctx, self.frame)
            if path != "terminal":
                # the button is a toggle: show it pressed exactly while the panel is open
                main_thread(self.ctx).post(self._sync_pressed)
        except Exception:
            log_exc("ask dispatch")

    def addStatusListener(self, listener, url):
        if url.Path == "toggle":
            self.listeners.append((listener, url))
            main_thread(self.ctx).post(self._sync_pressed)

    def removeStatusListener(self, listener, url):
        self.listeners = [(l, u) for l, u in self.listeners if l != listener]

    def _sync_pressed(self):
        shown = frame_doc(self.frame) is not None and deck_shown(self.frame)
        for listener, url in self.listeners:
            try:
                ev = uno.createUnoStruct("com.sun.star.frame.FeatureStateEvent")
                ev.FeatureURL, ev.IsEnabled, ev.Requery = url, True, False
                ev.State = uno.Any("boolean", shown)
                uno.invoke(listener, "statusChanged", (ev,))
            except Exception:
                log_exc("sync pressed")

    def getImplementationName(self):
        return self.IMPL

    def supportsService(self, name):
        return name in self.getSupportedServiceNames()

    def getSupportedServiceNames(self):
        return ("com.sun.star.frame.ProtocolHandler",)


# ---------------------------------------------------------------- test hook (sandbox only)

class TestHook(unohelper.Base, XJob, XServiceInfo):
    """execute((NamedValue action=..., ...)) -> JSON string. Inert unless LO_CLAUDE_TEST=1."""
    IMPL = "local.lo_claude.TestHook"
    pings = []

    def __init__(self, ctx):
        self.ctx = ctx

    def execute(self, args):
        if not TEST_MODE:
            return json.dumps({"error": "test hook disabled"})
        a = {nv.Name: nv.Value for nv in args}
        action = a.get("action")
        if action == "state":
            return json.dumps({uid: {"lines": c.lines, "status": c.status, "running": c.running,
                                     "session": c.session, "views": len(c.views), "kind": c.kind,
                                     "visible": sum(1 for v in c.views if v.shown()),
                                     "prompts": [v.c["prompt"].Model.Text for v in c.views],
                                     "model": MODEL_CHOICE.get("i", 0), "risky_armed": c.risky_armed,
                                     "status_tip": c.status_tip,
                                     "send_labels": [v.c["send"].Model.Label for v in c.views],
                                     "status_labels": [v.c["status"].Model.Label for v in c.views],
                                     "logs": [v.c["log"].Model.Text for v in c.views]}
                               for uid, c in CONVERSATIONS.items()} | {"_pings": TestHook.pings,
                                                              "_menu_calls": _MenuInterceptor.calls,
                                                              "_terminals": {k: p.poll() is None for k, p in TERMINALS.items()}})
        if action == "ping":
            sent = time.time()
            main_thread(self.ctx).post(lambda: TestHook.pings.append(round(time.time() - sent, 3)))
            return "{}"
        conv = CONVERSATIONS.get(a.get("doc"))
        if conv is None:
            return json.dumps({"error": "no panel for that document yet"})
        if action == "send":
            env = dict(os.environ, **json.loads(a.get("env", "{}")))
            main_thread(self.ctx).post(conv.send, a.get("text", ""), True,
                                       bool(a.get("allow_risky", False)), a.get("claude"), env)
            return "{}"
        if action == "click":
            for v in conv.views:
                main_thread(self.ctx).post(v.on_action, a.get("command"))
            return "{}"
        if action == "menu":
            for v in conv.views[:1]:
                main_thread(self.ctx).post(v.on_menu, int(a.get("item")))
            return "{}"
        if action == "ui":
            def apply():
                for v in conv.views:
                    if "prompt" in a:
                        v.c["prompt"].Model.Text = a["prompt"]
                    if "model" in a:
                        v.on_menu(MENU_MODEL + int(a["model"]))
            main_thread(self.ctx).post(apply)
            return "{}"
        return json.dumps({"error": f"unknown action {action}"})

    def getImplementationName(self):
        return self.IMPL

    def supportsService(self, name):
        return name in self.getSupportedServiceNames()

    def getSupportedServiceNames(self):
        return ("local.lo_claude.TestHook",)


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(PanelFactory, PanelFactory.IMPL,
                                         ("com.sun.star.ui.UIElementFactory",))
g_ImplementationHelper.addImplementation(StartupJob, StartupJob.IMPL, ("com.sun.star.task.Job",))
g_ImplementationHelper.addImplementation(AskHandler, AskHandler.IMPL,
                                         ("com.sun.star.frame.ProtocolHandler",))
g_ImplementationHelper.addImplementation(TestHook, TestHook.IMPL, ("local.lo_claude.TestHook",))
