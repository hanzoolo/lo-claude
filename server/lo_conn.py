"""Connection to a running LibreOffice over a UNO pipe, plus shared helpers.

LibreOffice must be listening on a pipe (the lo-claude extension sets this up;
tests start a headless instance with --accept). The pipe name is read from
LO_PIPE on every connect, so a test environment is always honoured.
"""
import functools
import os

import uno
from com.sun.star.beans import PropertyValue
from com.sun.star.connection import NoConnectException
from com.sun.star.lang import DisposedException

DEFAULT_PIPE = "lo-claude"


class LOError(Exception):
    """An error meant to be shown to Claude as-is."""


_state = {"desktop": None, "ctx": None, "pipe": None}


def pipe_name():
    return os.environ.get("LO_PIPE") or DEFAULT_PIPE


def _alive(desktop):
    try:
        desktop.getComponents()
        return True
    except Exception:
        return False


def connect():
    """Return (ctx, desktop) for the running LibreOffice, reconnecting if needed."""
    pipe = pipe_name()
    d = _state["desktop"]
    if d is not None and _state["pipe"] == pipe and _alive(d):
        return _state["ctx"], d
    _state.update(desktop=None, ctx=None, pipe=None)
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext(
        "com.sun.star.bridge.UnoUrlResolver", local)
    try:
        ctx = resolver.resolve(f"uno:pipe,name={pipe};urp;StarOffice.ComponentContext")
    except NoConnectException:
        raise LOError(
            f"LibreOffice isn't running, or wasn't started with the listener "
            f"(pipe '{pipe}'). Open LibreOffice and try again.") from None
    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    _state.update(desktop=desktop, ctx=ctx, pipe=pipe)
    return ctx, desktop


def desktop():
    return connect()[1]


def ctx():
    return connect()[0]


def create(service):
    c = ctx()
    return c.ServiceManager.createInstanceWithContext(service, c)


# ---------------------------------------------------------------- documents

KINDS = (
    ("writer", "com.sun.star.text.TextDocument"),
    ("calc", "com.sun.star.sheet.SpreadsheetDocument"),
    ("impress", "com.sun.star.presentation.PresentationDocument"),
    ("draw", "com.sun.star.drawing.DrawingDocument"),
    ("math", "com.sun.star.formula.FormulaProperties"),
)


def doc_kind(doc):
    for kind, service in KINDS:
        try:
            if doc.supportsService(service):
                return kind
        except Exception:
            pass
    return None


def doc_id(doc):
    try:
        return str(doc.RuntimeUID)
    except Exception:
        return str(id(doc))


def doc_title(doc):
    try:
        return doc.CurrentController.Frame.Title
    except Exception:
        pass
    try:
        return doc.Title or "Untitled"
    except Exception:
        return "Untitled"


def documents():
    """All open office documents (Writer/Calc/Impress/Draw), in desktop order."""
    out = []
    enum = desktop().Components.createEnumeration()
    while enum.hasMoreElements():
        comp = enum.nextElement()
        if doc_kind(comp):
            out.append(comp)
    return out


def doc_info(doc, active=None):
    url = doc.URL or ""
    info = {
        "id": doc_id(doc),
        "title": doc_title(doc),
        "kind": doc_kind(doc),
        "path": uno.fileUrlToSystemPath(url) if url.startswith("file:") else None,
        "modified": bool(doc.isModified()),
    }
    if active is not None:
        info["active"] = doc_id(doc) == doc_id(active)
    return info


def active_document():
    cur = desktop().getCurrentComponent()
    if cur is not None and doc_kind(cur):
        return cur
    docs = documents()
    return docs[0] if docs else None


def get_doc(doc_ref=None, kind=None):
    """Resolve a document reference (id, title or path; None = active document)."""
    if doc_ref in (None, "", "active"):
        doc = active_document()
        if doc is None:
            raise LOError("No document is open in LibreOffice.")
    else:
        doc = None
        for d in documents():
            info = doc_info(d)
            if doc_ref in (info["id"], info["title"], info["path"]) or \
                    (info["path"] and os.path.basename(info["path"]) == doc_ref):
                doc = d
                break
        if doc is None:
            raise LOError(f"No open document matches '{doc_ref}'. Use list_documents.")
    kinds = kind if isinstance(kind, tuple) else (kind,) if kind else ()
    if kinds and doc_kind(doc) not in kinds:
        raise LOError(f"'{doc_title(doc)}' is a {doc_kind(doc)} document; this tool needs "
                      f"{' or '.join(kinds)}.")
    return doc


class _NoUndo:
    def enterUndoContext(self, _):
        pass

    def leaveUndoContext(self):
        pass


class undo_group:
    """Group every change in the block into one Ctrl+Z step named 'Claude: <label>'.

    A plain class, not @contextmanager: contextlib assigns exc.__traceback__ when
    an exception passes through a generator, and on a pyuno exception that
    assignment is routed to the UNO struct and fails, masking the real error."""

    def __init__(self, doc, label):
        try:
            self.um = doc.UndoManager
        except Exception:            # Math documents have no API undo manager
            self.um = _NoUndo()
        self.label = f"Claude: {label}"

    def __enter__(self):
        self.um.enterUndoContext(self.label)
        return self

    def __exit__(self, *exc):
        self.um.leaveUndoContext()
        return False


def props(**kw):
    out = []
    for k, v in kw.items():
        p = PropertyValue()
        p.Name, p.Value = k, v
        out.append(p)
    return tuple(out)


def to_url(path):
    return uno.systemPathToFileUrl(os.path.abspath(os.path.expanduser(path)))


def parse_color(value):
    """'#RRGGBB' or 'RRGGBB' -> int, as UNO colour properties expect."""
    s = str(value).strip().lstrip("#")
    if len(s) != 6:
        raise LOError(f"Colour must be #RRGGBB, got '{value}'.")
    return int(s, 16)


def color_hex(value):
    if value is None or value < 0:
        return None
    return f"#{value & 0xFFFFFF:06X}"


# ---------------------------------------------------------------- errors

def uno_message(exc):
    msg = getattr(exc, "Message", None)
    if msg:
        # pyuno appends a C++ stack trace on some builds; keep the first line.
        return msg.strip().splitlines()[0]
    return str(exc) or exc.__class__.__name__


def tool_errors(fn):
    """Turn UNO exceptions into a single readable error line for Claude."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except LOError:
            raise
        except DisposedException:
            _state.update(desktop=None, ctx=None, pipe=None)
            raise LOError("The connection to LibreOffice was lost (was it closed?). Retry.") from None
        except uno.getClass("com.sun.star.uno.Exception") as e:
            raise LOError(f"{e.__class__.__name__}: {uno_message(e)}") from None
    return wrapper
