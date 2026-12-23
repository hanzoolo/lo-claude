"""Tools that work on any document: documents, selection, save/export, and the
two escape hatches (dispatch_command, run_uno_script) plus describe_object."""
import contextlib
import io
import os
import re
import traceback

import uno
from mcp.types import ToolAnnotations

import lo_conn as lo
from lo_conn import LOError, tool_errors

READ = ToolAnnotations(readOnlyHint=True)
EDIT = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
RISKY = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

FACTORIES = {"writer": "swriter", "calc": "scalc", "impress": "simpress", "draw": "sdraw",
             "math": "smath"}

SAVE_FILTERS = {
    "writer": {"odt": "writer8", "docx": "MS Word 2007 XML", "doc": "MS Word 97",
               "rtf": "Rich Text Format", "txt": "Text", "html": "HTML (StarWriter)"},
    "calc": {"ods": "calc8", "xlsx": "Calc MS Excel 2007 XML", "xls": "MS Excel 97",
             "csv": "Text - txt - csv (StarCalc)"},
    "impress": {"odp": "impress8", "pptx": "Impress MS PowerPoint 2007 XML",
                "ppt": "MS PowerPoint 97"},
    "draw": {"odg": "draw8", "pdf": "draw_pdf_Export"},
    "math": {"odf": "math8", "mml": "MathML XML (Math)"},
}
PDF_FILTERS = {"writer": "writer_pdf_Export", "calc": "calc_pdf_Export",
               "impress": "impress_pdf_Export", "draw": "draw_pdf_Export",
               "math": "math_pdf_Export"}

MAX_CELLS = 2000


def _check_target(path, overwrite):
    full = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(os.path.dirname(full)):
        raise LOError(f"Folder does not exist: {os.path.dirname(full)}")
    if os.path.exists(full) and not overwrite:
        raise LOError(f"{full} already exists. Pass overwrite=true to replace it.")
    return full


def _short(value, limit=200):
    s = repr(value)
    return s if len(s) <= limit else s[:limit] + "…"


# ---------------------------------------------------------------- path walker for describe_object

_TOKEN = re.compile(r"""\.?([A-Za-z_]\w*)|\[(-?\d+)\]|\[(['"])(.*?)\3\]""")


def resolve_path(path, doc):
    """Walk a read-only path like doc.Sheets['Sheet1'] or doc.DrawPages[0].
    Only attribute/property reads, getByIndex and getByName are allowed."""
    path = (path or "doc").strip()
    roots = {
        "doc": lambda: doc,
        "desktop": lo.desktop,
        "controller": lambda: doc.CurrentController,
        "selection": lambda: doc.CurrentController.getSelection(),
    }
    pos, obj, first = 0, None, True
    while pos < len(path):
        m = _TOKEN.match(path, pos)
        if not m:
            raise LOError(f"Can't parse path at: {path[pos:]!r}")
        name, index, _, key = m.groups()
        if first:
            if name not in roots:
                raise LOError(f"Path must start with one of: {', '.join(roots)}")
            obj = roots[name]()
            first = False
        elif name is not None:
            obj = getattr(obj, name)
        elif index is not None:
            i = int(index)
            obj = obj.getByIndex(i if i >= 0 else obj.getCount() + i)
        else:
            obj = obj.getByName(key)
        pos = m.end()
    return obj


def register(mcp):

    @mcp.tool(annotations=READ)
    @tool_errors
    def list_documents() -> list[dict]:
        """List every document open in LibreOffice (Writer, Calc, Impress, Draw).
        Each entry has an `id` that other tools accept as `doc`; `active` marks the
        document in the focused window."""
        active = lo.active_document()
        return [lo.doc_info(d, active) for d in lo.documents()]

    @mcp.tool(annotations=READ)
    @tool_errors
    def get_active_document(doc: str | None = None) -> dict:
        """Describe one document (default: the active one): kind, title, path,
        modified flag, plus a size summary (paragraphs/words, sheets, or slides)."""
        d = lo.get_doc(doc)
        info = lo.doc_info(d)
        kind = info["kind"]
        if kind == "writer":
            for p in ("ParagraphCount", "WordCount", "CharacterCount"):
                with contextlib.suppress(Exception):
                    info[p[0].lower() + p[1:]] = d.getPropertyValue(p)
            info["track_changes"] = bool(d.RecordChanges)
        elif kind == "calc":
            info["sheets"] = list(d.Sheets.ElementNames)
            info["active_sheet"] = d.CurrentController.ActiveSheet.Name
        elif kind in ("impress", "draw"):
            info["slides" if kind == "impress" else "pages"] = d.DrawPages.Count
        elif kind == "math":
            info["formula"] = d.Formula
        return info

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def open_document(path: str, read_only: bool = False) -> dict:
        """Open a file in LibreOffice in a new window (or return it if already open).
        Accepts any format LibreOffice reads: odt/docx/ods/xlsx/csv/odp/pptx/pdf…"""
        full = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(full):
            raise LOError(f"No such file: {full}")
        for d in lo.documents():
            if lo.doc_info(d)["path"] == full:
                return lo.doc_info(d) | {"already_open": True}
        d = lo.desktop().loadComponentFromURL(lo.to_url(full), "_blank", 0,
                                              lo.props(ReadOnly=read_only))
        if d is None:
            raise LOError(f"LibreOffice could not open {full}.")
        return lo.doc_info(d)

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def new_document(kind: str) -> dict:
        """Create a new empty document. kind: writer | calc | impress | draw | math."""
        if kind not in FACTORIES:
            raise LOError(f"kind must be one of {', '.join(FACTORIES)}")
        d = lo.desktop().loadComponentFromURL(f"private:factory/{FACTORIES[kind]}",
                                              "_blank", 0, ())
        return lo.doc_info(d)

    @mcp.tool(annotations=READ)
    @tool_errors
    def get_selection(doc: str | None = None) -> dict:
        """Return what the user has selected: text in Writer, the cell range and its
        values in Calc, the selected shapes' text in Impress/Draw."""
        d = lo.get_doc(doc)
        sel = d.CurrentController.getSelection()
        if sel is None:
            return {"kind": lo.doc_kind(d), "selection": None}
        if sel.supportsService("com.sun.star.text.TextRanges"):
            parts = [sel.getByIndex(i).getString() for i in range(sel.getCount())]
            return {"kind": "text", "ranges": parts}
        if sel.supportsService("com.sun.star.sheet.SheetCellRange") or \
                sel.supportsService("com.sun.star.sheet.SheetCell"):
            addr = sel.RangeAddress
            cells = (addr.EndColumn - addr.StartColumn + 1) * (addr.EndRow - addr.StartRow + 1)
            out = {"kind": "cells", "range": sel.AbsoluteName.replace("$", "")}
            if cells <= MAX_CELLS:
                out["formulas"] = [list(r) for r in sel.FormulaArray]
            else:
                out["note"] = f"{cells} cells selected; use read_range to page through them."
            return out
        if sel.supportsService("com.sun.star.sheet.SheetCellRanges"):
            return {"kind": "cells", "range": sel.RangeAddressesAsString.replace("$", "")}
        if sel.supportsService("com.sun.star.drawing.Shapes") or \
                sel.supportsService("com.sun.star.drawing.ShapeCollection"):
            shapes = [sel.getByIndex(i) for i in range(sel.getCount())]
            return {"kind": "shapes",
                    "shapes": [{"name": s.Name, "type": s.ShapeType,
                                "text": s.String if hasattr(s, "String") else None}
                               for s in shapes]}
        return {"kind": "other", "services": list(sel.SupportedServiceNames)}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def replace_selection(text: str, doc: str | None = None) -> dict:
        """Replace the user's current selection with `text`. Writer: the selected
        text (first range if several). Calc: a single selected cell (text starting
        with '=' becomes a formula). One undo step."""
        d = lo.get_doc(doc)
        sel = d.CurrentController.getSelection()
        with lo.undo_group(d, "replace selection"):
            if sel is not None and sel.supportsService("com.sun.star.text.TextRanges"):
                rng = sel.getByIndex(0)
                rng.setString(text)
                return {"replaced": True}
            if sel is not None and sel.supportsService("com.sun.star.sheet.SheetCell"):
                from tools_calc import normalize_formula
                sel.setFormula(normalize_formula(text) if text.startswith("=") else text)
                return {"replaced": True, "cell": sel.AbsoluteName.replace("$", "")}
        raise LOError("Select some text (Writer) or a single cell (Calc) first.")

    @mcp.tool(annotations=RISKY)
    @tool_errors
    def save_document(path: str | None = None, format: str | None = None,
                      overwrite: bool = False, doc: str | None = None) -> dict:
        """Save a document. Without `path`: save in place (only if it already has a
        file). With `path`: Save As, format taken from `format` or the extension
        (writer: odt docx doc rtf txt html · calc: ods xlsx xls csv · impress: odp
        pptx ppt). Refuses to replace an existing file unless overwrite=true."""
        d = lo.get_doc(doc)
        kind = lo.doc_kind(d)
        if path is None:
            if not d.hasLocation():
                raise LOError("This document has never been saved; give a path.")
            if d.isReadonly():
                raise LOError("Document is read-only; give a new path.")
            d.store()
            return lo.doc_info(d)
        full = _check_target(path, overwrite)
        ext = (format or os.path.splitext(full)[1].lstrip(".")).lower()
        filters = SAVE_FILTERS.get(kind, {})
        if ext not in filters:
            raise LOError(f"Can't save {kind} as '{ext}'. Options: {', '.join(filters)}")
        d.storeAsURL(lo.to_url(full), lo.props(FilterName=filters[ext], Overwrite=True))
        return lo.doc_info(d)

    @mcp.tool(annotations=RISKY)
    @tool_errors
    def export_pdf(path: str, pages: str | None = None, overwrite: bool = False,
                   doc: str | None = None) -> dict:
        """Export a document to PDF without changing where it is saved.
        `pages` is a page range like '1-3,5'."""
        d = lo.get_doc(doc)
        full = _check_target(path, overwrite)
        args = [*lo.props(FilterName=PDF_FILTERS[lo.doc_kind(d)], Overwrite=True)]
        if pages:
            fd = lo.props(PageRange=pages)[0]
            filter_data = lo.props(FilterData=None)[0]
            filter_data.Value = uno.Any("[]com.sun.star.beans.PropertyValue", (fd,))
            args.append(filter_data)
        uno.invoke(d, "storeToURL", (lo.to_url(full), tuple(args)))
        return {"pdf": full, "bytes": os.path.getsize(full)}

    @mcp.tool(annotations=RISKY)
    @tool_errors
    def close_document(discard_changes: bool = False, doc: str | None = None) -> dict:
        """Close a document window. Refuses if it has unsaved changes unless
        discard_changes=true."""
        d = lo.get_doc(doc)
        info = lo.doc_info(d)
        if d.isModified() and not discard_changes:
            raise LOError(f"'{info['title']}' has unsaved changes. Save it, or pass discard_changes=true.")
        if discard_changes:
            d.setModified(False)
        d.close(True)
        return {"closed": info["title"]}

    @mcp.tool(annotations=RISKY)
    @tool_errors
    def dispatch_command(command: str, args: dict | None = None,
                         doc: str | None = None) -> dict:
        """Run any LibreOffice menu/toolbar command (a '.uno:' command) on a
        document, e.g. '.uno:Bold', '.uno:InsertPagebreak', '.uno:SortAscending',
        '.uno:AcceptAllTrackedChanges', '.uno:UpdateAll'. `args` are the command's
        named arguments. This reaches nearly every feature in the menus. Avoid
        commands that open a dialog: they wait for the user to answer it."""
        d = lo.get_doc(doc)
        cmd = command if command.startswith(".uno:") else ".uno:" + command
        helper = lo.create("com.sun.star.frame.DispatchHelper")
        frame = d.CurrentController.Frame
        with lo.undo_group(d, cmd[5:]):
            res = helper.executeDispatch(frame, cmd, "", 0, lo.props(**(args or {})))
        state = getattr(res, "State", None)
        return {"command": cmd, "state": {0: "failure", 1: "success", 2: "dont_know"}.get(state, state)}

    @mcp.tool(annotations=READ)
    @tool_errors
    def describe_object(path: str = "doc", filter: str | None = None,
                        doc: str | None = None) -> dict:
        """Inspect the LibreOffice API so you can write run_uno_script code. `path`
        starts at doc | desktop | controller | selection and walks properties and
        indexes, e.g. "doc.Sheets['Sheet1']", "doc.DrawPages[0][1]",
        "doc.Text". Returns services, properties (with short values) and method
        names; `filter` keeps only names containing that text. Read-only."""
        d = lo.get_doc(doc)
        obj = resolve_path(path, d)
        if obj is None or isinstance(obj, (str, int, float, bool, tuple)):
            return {"path": path, "value": _short(obj)}
        flt = (filter or "").lower()
        keep = (lambda n: flt in n.lower()) if flt else (lambda n: True)
        out = {"path": path}
        with contextlib.suppress(Exception):
            out["implementation"] = obj.ImplementationName
        with contextlib.suppress(Exception):
            out["services"] = sorted(obj.SupportedServiceNames)
        insp = lo.create("com.sun.star.beans.Introspection").inspect(obj)
        all_ = uno.getConstantByName("com.sun.star.beans.PropertyConcept.ALL")
        props = {}
        for p in insp.getProperties(all_):
            if not keep(p.Name):
                continue
            try:
                val = getattr(obj, p.Name)
                props[p.Name] = _short(val, 80) if isinstance(val, (str, int, float, bool, tuple)) \
                    or val is None else f"<{p.Type.typeName}>"
            except Exception:
                props[p.Name] = f"<{p.Type.typeName}>"
        out["properties"] = props
        mall = uno.getConstantByName("com.sun.star.beans.MethodConcept.ALL")
        out["methods"] = sorted({m.Name for m in insp.getMethods(mall) if keep(m.Name)})
        with contextlib.suppress(Exception):
            out["element_names"] = list(obj.ElementNames)[:100]
        with contextlib.suppress(Exception):
            out["count"] = obj.getCount()
        return out

    @mcp.tool(annotations=RISKY)
    @tool_errors
    def run_uno_script(code: str, doc: str | None = None) -> dict:
        """Run Python against the LibreOffice API for anything the other tools
        don't cover. In scope: `doc` (target document), `desktop`, `ctx`, `uno`,
        `create(service_name)`, `props(**kw)` (PropertyValue tuple). Assign to
        `result` to return a value; print() output is returned too. All changes form
        one undo step. Use describe_object first to find the right API."""
        d = lo.get_doc(doc) if (doc or lo.active_document() is not None) else None
        ns = {"doc": d, "desktop": lo.desktop(), "ctx": lo.ctx(), "uno": uno,
              "create": lo.create, "props": lo.props, "result": None}
        buf = io.StringIO()
        group = lo.undo_group(d, "script") if d is not None else contextlib.nullcontext()
        try:
            with group, contextlib.redirect_stdout(buf):
                exec(compile(code, "<run_uno_script>", "exec"), ns)
        except Exception as e:
            tb = traceback.format_exc(limit=3).splitlines()
            msg = lo.uno_message(e) if hasattr(e, "Message") else str(e)
            raise LOError(f"{e.__class__.__name__}: {msg}\n" + "\n".join(tb[-4:])
                          + (f"\nstdout:\n{buf.getvalue()[-2000:]}" if buf.getvalue() else "")) from None
        out = buf.getvalue()
        return {"stdout": out[-10000:], "result": _short(ns.get("result"), 10000)}
