#!/usr/bin/env python3
"""End-to-end tests for lo-claude against a SANDBOX LibreOffice.

Starts `soffice --headless` with its own throwaway profile on pipe
'lo-claude-test', drives the MCP server over stdio exactly as Claude Code does,
and re-checks results through a separate UNO connection. Never touches the
user's LibreOffice, profile, or documents.

    python3 tests/run_tests.py [writer|calc|impress|common ...]   (default: all)
    TEST_DIR=/some/scratch/dir   where fixtures and the profile go (default: mkdtemp)
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback

import uno
from com.sun.star.connection import NoConnectException
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "server", "lo_mcp.py")
PIPE = "lo-claude-test"
assert PIPE != "lo-claude", "tests must never use the live pipe"

RESULTS = {"pass": 0, "fail": 0}


def check(name, cond, detail=""):
    if cond:
        RESULTS["pass"] += 1
        print(f"  PASS {name}")
    else:
        RESULTS["fail"] += 1
        print(f"  FAIL {name}  {detail}")


# ---------------------------------------------------------------- sandbox LibreOffice

class Sandbox:
    def __init__(self, base):
        self.base = base
        self.profile = os.path.join(base, "lo-profile")
        self.proc = None

    def start(self):
        os.makedirs(self.profile, exist_ok=True)
        self.proc = subprocess.Popen(
            ["soffice", "--headless", "--norestore", "--nologo", "--nodefault",
             f"-env:UserInstallation=file://{self.profile}",
             f"--accept=pipe,name={PIPE};urp;StarOffice.ComponentContext"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        local = uno.getComponentContext()
        resolver = local.ServiceManager.createInstanceWithContext(
            "com.sun.star.bridge.UnoUrlResolver", local)
        for _ in range(60):
            try:
                self.ctx = resolver.resolve(f"uno:pipe,name={PIPE};urp;StarOffice.ComponentContext")
                break
            except NoConnectException:
                time.sleep(0.5)
        else:
            raise RuntimeError("sandbox soffice did not start")
        self.desktop = self.ctx.ServiceManager.createInstanceWithContext(
            "com.sun.star.frame.Desktop", self.ctx)

    def doc(self, doc_id):
        enum = self.desktop.Components.createEnumeration()
        while enum.hasMoreElements():
            d = enum.nextElement()
            if str(getattr(d, "RuntimeUID", "")) == doc_id:
                return d
        raise KeyError(doc_id)

    def stop(self):
        try:
            self.desktop.terminate()
        except Exception:
            pass
        if self.proc:
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# ---------------------------------------------------------------- MCP client

class Client:
    def __init__(self, session):
        self.s = session

    async def call(self, _tool, **args):
        r = await self.s.call_tool(_tool, args)
        if r.isError:
            return False, " ".join(c.text for c in r.content if hasattr(c, "text"))
        sc = r.structuredContent
        if sc is not None:
            return True, sc["result"] if set(sc) == {"result"} else sc
        return True, json.loads(r.content[0].text)

    async def ok(self, _tool, **args):
        good, data = await self.call(_tool, **args)
        if not good:
            raise AssertionError(f"{_tool} failed: {data}")
        return data


def server_params(pipe=PIPE):
    env = dict(os.environ, LO_PIPE=pipe)
    return StdioServerParameters(command=sys.executable, args=[SERVER], env=env)


# ---------------------------------------------------------------- suites

async def suite_common(c, sb, tmp):
    print("common")
    good, msg = await c.call("list_documents")
    check("list_documents works with nothing open", good and msg == [], msg)
    w = await c.ok("new_document", kind="writer")
    check("new_document writer", w["kind"] == "writer")
    docs = await c.ok("list_documents")
    check("list_documents shows it", any(d["id"] == w["id"] for d in docs), docs)
    info = await c.ok("get_active_document", doc=w["id"])
    check("get_active_document", info["kind"] == "writer" and "track_changes" in info, info)

    d = await c.ok("describe_object", path="doc.Text", filter="insert", doc=w["id"])
    check("describe_object lists methods", "insertString" in d["methods"], d.get("methods"))
    good, msg = await c.call("describe_object", path="doc.dispose()", doc=w["id"])
    check("describe_object refuses calls", not good, msg)

    r = await c.ok("run_uno_script", doc=w["id"],
                   code="doc.Text.setString('from script')\nprint('hi')\nresult = doc.Text.getString()")
    check("run_uno_script result+stdout", "from script" in r["result"] and "hi" in r["stdout"], r)
    um = sb.doc(w["id"]).UndoManager
    check("run_uno_script is one undo step", um.getCurrentUndoActionTitle() == "Claude: script",
          um.getCurrentUndoActionTitle())
    good, msg = await c.call("run_uno_script", code="raise ValueError('boom')", doc=w["id"])
    check("run_uno_script reports errors", not good and "boom" in msg, msg)

    r = await c.ok("dispatch_command", command="SelectAll", doc=w["id"])
    check("dispatch_command", r["state"] in ("success", "dont_know", None), r)

    path = os.path.join(tmp, "common.odt")
    good, msg = await c.call("save_document", doc=w["id"])
    check("save in place refuses unsaved-new doc", not good and "path" in msg, msg)
    s = await c.ok("save_document", path=path, doc=w["id"])
    check("save_document odt", os.path.isfile(path) and s["path"] == path, s)
    good, msg = await c.call("save_document", path=path, doc=w["id"])
    check("save_document refuses overwrite", not good and "exists" in msg, msg)
    s = await c.ok("save_document", path=os.path.join(tmp, "common.docx"), doc=w["id"])
    check("save_document docx", os.path.isfile(os.path.join(tmp, "common.docx")))
    p = await c.ok("export_pdf", path=os.path.join(tmp, "common.pdf"), pages="1", doc=w["id"])
    check("export_pdf", p["bytes"] > 500, p)
    with open(p["pdf"], "rb") as f:
        check("export_pdf is a PDF", f.read(5) == b"%PDF-")

    sb.doc(w["id"]).Text.setString("unsaved edit")
    good, msg = await c.call("close_document", doc=w["id"])
    check("close_document refuses unsaved changes", not good and "unsaved" in msg, msg)
    await c.ok("close_document", doc=w["id"], discard_changes=True)
    o = await c.ok("open_document", path=os.path.join(tmp, "common.docx"))
    check("open_document docx", o["kind"] == "writer" and o["path"].endswith("common.docx"), o)
    o2 = await c.ok("open_document", path=os.path.join(tmp, "common.docx"))
    check("open_document twice returns same doc", o2.get("already_open") and o2["id"] == o["id"], o2)
    await c.ok("close_document", doc=o["id"], discard_changes=True)
    good, msg = await c.call("open_document", path=os.path.join(tmp, "missing.odt"))
    check("open_document missing file", not good and "No such file" in msg, msg)


async def suite_writer(c, sb, tmp):
    print("writer")
    w = await c.ok("new_document", kind="writer")
    D = w["id"]
    doc = sb.doc(D)
    await c.ok("insert_text", text="Report title\nIntro paragraph.", doc=D)
    await c.ok("insert_text", text="Section A", style="Heading 1", doc=D)
    await c.ok("insert_text", text="Body under A. The quick brown fox.\nSecond body line.", doc=D)
    t = await c.ok("get_text", doc=D)
    texts = [p.get("text") for p in t["paragraphs"]]
    check("insert_text at end (no leading blank)",
          texts == ["Report title", "Intro paragraph.", "Section A",
                    "Body under A. The quick brown fox.", "Second body line."], texts)
    o = await c.ok("get_outline", doc=D)
    check("get_outline heading", o["outline"] == [{"i": 2, "level": 1, "text": "Section A"}], o)
    check("one undo step per insert",
          doc.UndoManager.getCurrentUndoActionTitle() == "Claude: insert text")

    t = await c.ok("get_text", start=1, count=2, doc=D)
    check("get_text paging", len(t["paragraphs"]) == 2 and t["next_start"] == 3, t)

    r = await c.ok("find_replace", find="quick", replace="slow", doc=D)
    check("find_replace count", r["replaced"] == 1, r)
    f = await c.ok("find_text", find="slow", doc=D)
    check("find_text", f["count"] == 1)
    doc.UndoManager.undo()
    check("undo reverts find_replace", "quick" in doc.Text.getString())
    doc.UndoManager.redo()
    r = await c.ok("find_replace", find=r"(\w+) fox", replace="$1 cat", regex=True, doc=D)
    check("find_replace regex groups", "brown cat" in doc.Text.getString(), doc.Text.getString())

    await c.ok("format_text", find="brown", bold=True, color="#FF0000", doc=D)
    rng = doc.createSearchDescriptor()
    rng.SearchString = "brown"
    hit = doc.findFirst(rng)
    check("format_text bold+colour", hit.CharWeight == 150.0 and hit.CharColor == 0xFF0000,
          (hit.CharWeight, hit.CharColor))
    await c.ok("format_text", start=1, end=1, italic=True, align="center", doc=D)

    await c.ok("set_paragraph_style", style="Heading 2", start=0, doc=D)
    o = await c.ok("get_outline", doc=D)
    check("set_paragraph_style", o["outline"][0] == {"i": 0, "level": 2, "text": "Report title"}, o)
    good, msg = await c.call("set_paragraph_style", style="No Such Style", start=0, doc=D)
    check("set_paragraph_style unknown style", not good and "list_styles" in msg, msg)
    st = await c.ok("list_styles", doc=D)
    check("list_styles used", "Heading 1" in st["styles"] and "Heading 2" in st["styles"], st)
    await c.ok("set_paragraph_style", style="Body Text", start=1, doc=D)

    await c.ok("insert_text", text="Inserted before intro", at="before_paragraph", paragraph=1, doc=D)
    await c.ok("insert_text", text="Inserted after intro", at="after_paragraph", paragraph=2, doc=D)
    t = await c.ok("get_text", doc=D)
    texts = [p.get("text") for p in t["paragraphs"]]
    check("insert before/after paragraph",
          texts[:4] == ["Report title", "Inserted before intro", "Intro paragraph.", "Inserted after intro"],
          texts)

    await c.ok("set_paragraph_text", paragraph=1, text="Rewritten line", doc=D)
    t = await c.ok("get_text", doc=D)
    check("set_paragraph_text", t["paragraphs"][1]["text"] == "Rewritten line")
    n_before = t["total"]
    await c.ok("delete_paragraphs", start=1, end=1, doc=D)
    await c.ok("delete_paragraphs", start=n_before - 2, doc=D)          # the last paragraph
    t = await c.ok("get_text", doc=D)
    texts = [p.get("text") for p in t["paragraphs"]]
    check("delete_paragraphs middle + last",
          t["total"] == n_before - 2 and "Rewritten line" not in texts and texts[-1] != "Second body line.",
          texts)

    tb = await c.ok("insert_table", rows=[["Item", "Qty"], ["apples", 3], ["pears", 4.5]],
                    after_paragraph=0, doc=D)
    o = await c.ok("get_outline", doc=D)
    tables = [x for x in o["outline"] if x.get("type") == "table"]
    check("insert_table placed after paragraph 0",
          tables and tables[0]["i"] == 1 and tables[0]["rows"] == 3, o)
    table = doc.TextTables.getByName(tb["table"])
    check("insert_table numeric cell", table.getCellByName("B3").getValue() == 4.5)

    t_before = doc.Text.getString()
    await c.ok("add_comment", find="brown", comment="Is this colour right?", doc=D)
    cm = await c.ok("list_comments", doc=D)
    check("add_comment + list_comments",
          cm["comments"] and cm["comments"][0]["comment"] == "Is this colour right?"
          and cm["comments"][0]["author"] == "Claude", cm)
    check("add_comment keeps the text", doc.Text.getString() == t_before)

    await c.ok("set_track_changes", on=True, doc=D)
    await c.ok("find_replace", find="Section A", replace="Section Alpha", doc=D)
    tc = await c.ok("list_tracked_changes", doc=D)
    check("track changes records edits", len(tc["changes"]) >= 1, tc)
    await c.ok("dispatch_command", command=".uno:AcceptAllTrackedChanges", doc=D)
    tc = await c.ok("list_tracked_changes", doc=D)
    check("accept all via dispatch", tc["changes"] == [], tc)
    await c.ok("set_track_changes", on=False, doc=D)

    # selection: select 'Body under' via UNO, then read/replace it through the tools
    sd = doc.createSearchDescriptor()
    sd.SearchString = "Body under"
    doc.CurrentController.select(doc.findFirst(sd))
    s = await c.ok("get_selection", doc=D)
    check("get_selection text", s == {"kind": "text", "ranges": ["Body under"]}, s)
    await c.ok("replace_selection", text="Text below", doc=D)
    check("replace_selection", "Text below A." in doc.Text.getString())

    vc = doc.CurrentController.ViewCursor
    vc.gotoEnd(False)
    await c.ok("insert_text", text=" (end)", at="cursor", doc=D)
    check("insert_text at cursor", doc.Text.getString().endswith(" (end)"), doc.Text.getString()[-30:])

    good, msg = await c.call("get_outline", doc="nope")
    check("unknown doc reference", not good and "list_documents" in msg, msg)
    calc = await c.ok("new_document", kind="calc")
    good, msg = await c.call("get_outline", doc=calc["id"])
    check("wrong document kind", not good and "needs writer" in msg, msg)
    await c.ok("close_document", doc=calc["id"], discard_changes=True)
    await c.ok("close_document", doc=D, discard_changes=True)


async def suite_calc(c, sb, tmp):
    print("calc")
    w = await c.ok("new_document", kind="calc")
    D = w["id"]
    doc = sb.doc(D)
    sh = doc.Sheets.getByIndex(0)
    r = await c.ok("write_range", start="A1", doc=D, values=[
        ["Fruit", "Qty", "Price"], ["apple", 3, 1.5], ["pear", 5, 2], ["fig", 1, 4.25],
        ["Total", "=SUM(B2:B4)", "=SUMPRODUCT(B2:B4;C2:C4)"]])
    check("write_range", r["range"] == "A1:C5" and r["formulas"] == 2 and "formula_errors" not in r, r)
    check("formula computed", sh.getCellRangeByName("B5").getValue() == 9
          and sh.getCellRangeByName("C5").getValue() == 3 * 1.5 + 5 * 2 + 4.25)
    check("write_range one undo step",
          doc.UndoManager.getCurrentUndoActionTitle() == "Claude: write cells")

    r = await c.ok("write_range", start="E1", values=[["=SUM(B2,B3)", "=IF(B2>2,\"big\",\"small\")"]], doc=D)
    check("comma-separated formulas work", "formula_errors" not in r and
          sh.getCellRangeByName("E1").getValue() == 8 and
          sh.getCellRangeByName("F1").getString() == "big",
          (r, sh.getCellRangeByName("E1").getValue(), sh.getCellRangeByName("F1").getString()))
    r = await c.ok("write_range", start="E2", values=[["=NOSUCHFUNC(1)"]], doc=D)
    check("formula errors reported", "E2" in r.get("formula_errors", {}), r)
    await c.ok("clear_range", range="E1:F2", doc=D)
    check("clear_range", sh.getCellRangeByName("E1").getFormula() == "")

    rd = await c.ok("read_range", range="A1:C5", doc=D)
    check("read_range values", rd["values"][1] == ["apple", 3.0, 1.5] and rd["values"][4][1] == 9.0, rd)
    check("read_range formulas", rd["formulas"] == {"B5": "=SUM(B2:B4)", "C5": "=SUMPRODUCT(B2:B4;C2:C4)"},
          rd.get("formulas"))
    u = await c.ok("get_used_range", doc=D)
    check("get_used_range", u["range"] == "A1:C5" and u["rows"] == 5, u)

    await c.ok("format_range", range="A1:C1", bold=True, background="#DDEEFF", borders=True, doc=D)
    await c.ok("format_range", range="C2:C5", number_format="[$$-409]#,##0.00", align="right",
               autofit_columns=True, doc=D)
    check("format bold+bg", sh.getCellRangeByName("B1").CharWeight == 150.0
          and sh.getCellRangeByName("B1").CellBackColor == 0xDDEEFF)
    check("number format applied", sh.getCellRangeByName("C3").getPropertyValue("NumberFormat") != 0)
    check("borders", sh.getCellRangeByName("A1").TopBorder.OuterLineWidth > 0)

    await c.ok("sort_range", range="A1:C4", by="C", ascending=False, doc=D)
    rd = await c.ok("read_range", range="A2:A4", doc=D)
    check("sort_range desc by price", [r[0] for r in rd["values"]] == ["fig", "pear", "apple"], rd)

    m = await c.ok("manage_sheet", action="add", name="Summary", doc=D)
    check("add sheet", m["sheets"][-1] == "Summary", m)
    await c.ok("write_range", start="Summary!A1", values=[["=Sheet1.B5*2"]], doc=D)
    check("sheet-prefixed range", doc.Sheets.getByName("Summary").getCellRangeByName("A1").getValue() == 18)
    await c.ok("manage_sheet", action="rename", name="Summary", new_name="Totals", doc=D)
    await c.ok("manage_sheet", action="activate", name="Totals", doc=D)
    ls = await c.ok("list_sheets", doc=D)
    check("rename + activate", [s["name"] for s in ls["sheets"]] == ["Sheet1", "Totals"]
          and ls["sheets"][1]["active"], ls)
    await c.ok("manage_sheet", action="delete", name="Totals", doc=D)
    doc.UndoManager.undo()
    check("sheet delete is undoable", doc.Sheets.hasByName("Totals"), list(doc.Sheets.ElementNames))
    await c.ok("manage_sheet", action="activate", name="Sheet1", doc=D)

    ch = await c.ok("insert_chart", data_range="A1:B4", chart_type="column", title="Qty", doc=D)
    check("insert_chart", sh.Charts.hasByName(ch["chart"]), ch)
    ch2 = await c.ok("insert_chart", data_range="A1:C4", chart_type="pie", anchor="H20", doc=D)
    check("second chart gets own name", ch2["chart"] != ch["chart"] and sh.Charts.Count == 2)

    doc.CurrentController.select(sh.getCellRangeByName("A2:B3"))
    s = await c.ok("get_selection", doc=D)
    check("get_selection cells", s["range"].endswith("A2:B3") and s["formulas"][0][0] == "fig", s)
    doc.CurrentController.select(sh.getCellRangeByName("D1"))
    await c.ok("replace_selection", text="=B5+1", doc=D)
    check("replace_selection cell formula", sh.getCellRangeByName("D1").getValue() == 10)

    await c.ok("write_range", start="A10", values=[[i] for i in range(3000)], doc=D)
    rd = await c.ok("read_range", range="A10:B3009", doc=D)
    check("read_range pages big ranges", len(rd["values"]) == 1000 and rd["next_range"] == "A1010:B3009",
          (len(rd["values"]), rd.get("next_range")))
    good, msg = await c.call("read_range", range="not a range", doc=D)
    check("bad range message", not good and "A1 notation" in msg, msg)
    await c.ok("recalculate", doc=D)
    path = os.path.join(tmp, "calc.xlsx")
    await c.ok("save_document", path=path, doc=D)
    check("save xlsx", os.path.getsize(path) > 1000)
    await c.ok("close_document", doc=D, discard_changes=True)


def tiny_png(path, w=40, h=20):
    import struct
    import zlib
    raw = b"".join(b"\x00" + b"\xff\x80\x00" * w for _ in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))  # noqa: E731
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


async def suite_impress(c, sb, tmp):
    print("impress")
    w = await c.ok("new_document", kind="impress")
    D = w["id"]
    doc = sb.doc(D)
    ls = await c.ok("list_slides", doc=D)
    check("list_slides new deck", len(ls["slides"]) == 1 and ls["slide_size_cm"][0] > 20, ls)
    first_layout = ls["slides"][0]["layout"]
    await c.ok("set_slide_text", index=0, title="Quarterly review", body="Prepared by Claude", doc=D)
    check("title slide text", ls["slides"][0]["shapes"] >= 1 and
          (await c.ok("list_slides", doc=D))["slides"][0]["title"] == "Quarterly review", first_layout)

    a = await c.ok("add_slide", title="Agenda", body="Results\n\tRevenue\n\tCosts\nNext steps",
                   notes="Keep this under a minute.", doc=D)
    check("add_slide at end", a == {"slide": 1, "slides": 2}, a)
    rs = await c.ok("read_slide", index=1, doc=D)
    bodies = [s for s in rs["shapes"] if s["type"] == "OutlinerShape"]
    check("bullets text", bodies and bodies[0]["text"] == "Results\nRevenue\nCosts\nNext steps", rs)
    check("speaker notes", rs["notes"] == "Keep this under a minute.", rs["notes"])
    body_shape = [s for s in (doc.DrawPages.getByIndex(1).getByIndex(i)
                              for i in range(doc.DrawPages.getByIndex(1).Count))
                  if s.ShapeType.endswith("OutlinerShape")][0]
    levels = [p.NumberingLevel for p in iter_paras(body_shape)]
    check("sub-bullet levels", levels == [0, 1, 1, 0], levels)
    check("add_slide one undo step", doc.UndoManager.getCurrentUndoActionTitle() == "Claude: add slide")

    a = await c.ok("add_slide", layout="title_only", title="Inserted", after=0, doc=D)
    check("add_slide after=0 lands at 1", a["slide"] == 1, a)
    a = await c.ok("add_slide", layout="title_two_content", title="Compare",
                   body="Left 1\nLeft 2\n---\nRight 1", doc=D)
    rs = await c.ok("read_slide", index=a["slide"], doc=D)
    cols = sorted((s["x"], s["text"]) for s in rs["shapes"] if s["type"] == "OutlinerShape")
    check("two-column body", [t for _, t in cols] == ["Left 1\nLeft 2", "Right 1"], cols)
    ls = await c.ok("list_slides", doc=D)
    check("slide order", [s["title"] for s in ls["slides"]] ==
          ["Quarterly review", "Inserted", "Agenda", "Compare"], ls)

    b = await c.ok("add_slide", layout="blank", doc=D)
    good, msg = await c.call("set_slide_text", index=b["slide"], body="x", doc=D)
    check("blank layout body -> helpful error", not good and "add_text_box" in msg, msg)
    t = await c.ok("add_text_box", index=b["slide"], text="Free text", x=2, y=3, width=10,
                   font_size=28, doc=D)
    png = os.path.join(tmp, "img.png")
    tiny_png(png)
    im = await c.ok("add_image", index=b["slide"], path=png, width=8, doc=D)
    check("add_image keeps aspect", im["size_cm"] == [8.0, 4.0], im)
    rs = await c.ok("read_slide", index=b["slide"], doc=D)
    check("text box + image on slide",
          [s["type"] for s in rs["shapes"]] == ["TextShape", "GraphicObjectShape"]
          and rs["shapes"][0]["text"] == "Free text", rs)
    await c.ok("set_slide_text", index=b["slide"], shape=0, text="Edited box", doc=D)
    await c.ok("set_notes", index=b["slide"], notes="new notes", doc=D)
    rs = await c.ok("read_slide", index=b["slide"], doc=D)
    check("set shape text + notes", rs["shapes"][0]["text"] == "Edited box" and rs["notes"] == "new notes")

    dup = await c.ok("duplicate_slide", index=2, doc=D)
    ls = await c.ok("list_slides", doc=D)
    check("duplicate_slide", dup["slide"] == 3 and ls["slides"][3]["title"] == "Agenda", ls)
    await c.ok("delete_slide", index=3, doc=D)
    check("delete_slide", doc.DrawPages.Count == 5)
    doc.UndoManager.undo()
    check("delete_slide undoable", doc.DrawPages.Count == 6, doc.DrawPages.Count)

    titles = lambda ls: [x["title"] for x in ls["slides"]]  # noqa: E731
    expect = titles(await c.ok("list_slides", doc=D))
    for frm, to in [(4, 0), (0, 5), (1, 3), (3, 1), (2, 4)]:
        r = await c.ok("move_slide", index=frm, to=to, doc=D)
        expect.insert(to, expect.pop(frm))
    got = titles(await c.ok("list_slides", doc=D))
    check("move_slide first/last/up/down", got == expect, (expect, got))
    check("move_slide one undo step", doc.UndoManager.getCurrentUndoActionTitle() == "Claude: move slide")
    doc.UndoManager.undo()
    expect.insert(2, expect.pop(4))
    got = titles(await c.ok("list_slides", doc=D))
    check("move_slide undo", got == expect, (expect, got))

    path = os.path.join(tmp, "deck.pptx")
    await c.ok("save_document", path=path, doc=D)
    check("save pptx", os.path.getsize(path) > 5000)
    p = await c.ok("export_pdf", path=os.path.join(tmp, "deck.pdf"), doc=D)
    check("export deck pdf", p["bytes"] > 1000)
    await c.ok("close_document", doc=D, discard_changes=True)


async def suite_draw(c, sb, tmp):
    print("draw")
    w = await c.ok("new_document", kind="draw")
    D = w["id"]
    doc = sb.doc(D)
    ls = await c.ok("list_slides", doc=D)
    check("draw: list pages", len(ls["slides"]) == 1 and ls["slides"][0]["layout"] is None, ls)
    a = await c.ok("add_slide", doc=D)
    check("draw: add page", a == {"slide": 1, "slides": 2}, a)
    good, msg = await c.call("add_slide", title="x", doc=D)
    check("draw: titles refused with a hint", not good and "add_text_box" in msg, msg)
    t = await c.ok("add_text_box", index=1, text="Label A", x=3, y=3, width=6, doc=D)
    rs = await c.ok("read_slide", index=1, doc=D)
    check("draw: text box", rs["shapes"][0]["text"] == "Label A" and rs["notes"] is None, rs)
    await c.ok("set_slide_text", index=1, shape=0, text="Label B", doc=D)
    check("draw: edit shape text", doc.DrawPages.getByIndex(1).getByIndex(0).String == "Label B")
    good, msg = await c.call("set_notes", index=0, notes="x", doc=D)
    check("draw: notes refused clearly", not good and "Draw pages" in msg, msg)
    await c.ok("duplicate_slide", index=1, doc=D)
    await c.ok("delete_slide", index=0, doc=D)
    check("draw: duplicate + delete", doc.DrawPages.Count == 2)
    p = await c.ok("export_pdf", path=os.path.join(tmp, "draw.pdf"), doc=D)
    check("draw: export pdf", p["bytes"] > 500)
    good, msg = await c.call("get_outline", doc=D)
    check("draw: Writer tool refused", not good and "needs writer" in msg, msg)
    await c.ok("close_document", doc=D, discard_changes=True)


async def suite_math(c, sb, tmp):
    print("math")
    w = await c.ok("new_document", kind="math")
    D = w["id"]
    check("math: new_document kind", w["kind"] == "math", w)
    f = await c.ok("get_formula", doc=D)
    check("math: empty formula", f["formula"] == "", f)
    r = await c.ok("set_formula", formula="x = {-b +- sqrt{b^2 - 4ac}} over {2a}", doc=D)
    check("math: set_formula", sb.doc(D).Formula.startswith("x = {-b"), r)
    info = await c.ok("get_active_document", doc=D)
    check("math: get_active_document shows formula", info["formula"].startswith("x ="), info)
    good, msg = await c.call("list_slides", doc=D)
    check("math: slide tool refused", not good and "needs impress or draw" in msg, msg)
    p = await c.ok("export_pdf", path=os.path.join(tmp, "math.pdf"), doc=D)
    check("math: export pdf", p["bytes"] > 500)
    s = await c.ok("save_document", path=os.path.join(tmp, "formula.odf"), doc=D)
    check("math: save odf", os.path.getsize(os.path.join(tmp, "formula.odf")) > 1000)
    await c.ok("close_document", doc=D, discard_changes=True)


def iter_paras(shape):
    enum = shape.Text.createEnumeration()
    while enum.hasMoreElements():
        yield enum.nextElement()


SUITES = {"common": suite_common, "writer": suite_writer, "calc": suite_calc,
          "impress": suite_impress, "draw": suite_draw, "math": suite_math}


async def suite_not_running():
    print("not running")
    async with stdio_client(server_params("lo-claude-no-such-pipe")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            c = Client(s)
            good, msg = await c.call("list_documents")
            check("clear error when LibreOffice isn't listening",
                  not good and "isn't running" in msg, msg)


async def main(names):
    tmp = os.environ.get("TEST_DIR") or tempfile.mkdtemp(prefix="lo-claude-test-")
    os.makedirs(tmp, exist_ok=True)
    print(f"sandbox dir: {tmp}")
    await suite_not_running()
    sb = Sandbox(tmp)
    sb.start()
    try:
        async with stdio_client(server_params()) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = await s.list_tools()
                print(f"server exposes {len(tools.tools)} tools")
                c = Client(s)
                for n in names:
                    try:
                        await SUITES[n](c, sb, tmp)
                    except Exception:
                        RESULTS["fail"] += 1
                        print(f"  FAIL {n} suite crashed:\n{traceback.format_exc()}")
    finally:
        sb.stop()
    print(f"\n{RESULTS['pass']} passed, {RESULTS['fail']} failed")
    return RESULTS["fail"] == 0


if __name__ == "__main__":
    wanted = sys.argv[1:] or list(SUITES)
    sys.exit(0 if asyncio.run(main(wanted)) else 1)
