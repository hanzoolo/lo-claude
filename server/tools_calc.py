"""Calc tools. Ranges are A1 notation ('B2:D10'), optionally prefixed with a sheet
('Sheet1.B2:D10' or 'Sheet1!B2:D10'); otherwise the `sheet` argument or the active
sheet is used."""
import re

import uno

import lo_conn as lo
from lo_conn import LOError, tool_errors
from tools_common import EDIT, MAX_CELLS, READ, RISKY

BOLD = uno.getConstantByName("com.sun.star.awt.FontWeight.BOLD")
NORMAL_WEIGHT = uno.getConstantByName("com.sun.star.awt.FontWeight.NORMAL")
ITALIC = uno.Enum("com.sun.star.awt.FontSlant", "ITALIC")
UPRIGHT = uno.Enum("com.sun.star.awt.FontSlant", "NONE")

CHART_TYPES = {
    "column": ("com.sun.star.chart.BarDiagram", {"Vertical": False}),
    "bar": ("com.sun.star.chart.BarDiagram", {"Vertical": True}),
    "line": ("com.sun.star.chart.LineDiagram", {}),
    "area": ("com.sun.star.chart.AreaDiagram", {}),
    "pie": ("com.sun.star.chart.PieDiagram", {}),
    "scatter": ("com.sun.star.chart.XYDiagram", {}),
}


def col_name(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def addr_name(col, row):
    return f"{col_name(col)}{row + 1}"


def get_sheet(doc, name=None):
    if not name:
        return doc.CurrentController.ActiveSheet
    if not doc.Sheets.hasByName(name):
        raise LOError(f"No sheet '{name}'. Sheets: {', '.join(doc.Sheets.ElementNames)}")
    return doc.Sheets.getByName(name)


def split_range(ref, sheet_name=None):
    """'Sheet1!A1:B2' / 'Sheet 1.A1' / 'A1:B2' -> (sheet name or None, 'A1:B2')."""
    ref = ref.strip().replace("$", "")
    m = re.match(r"^(?:'([^']+)'|([^.!]+))[.!]([A-Za-z]+\d+(?::[A-Za-z]+\d+)?)$", ref)
    if m:
        return m.group(1) or m.group(2), m.group(3).upper()
    if not re.match(r"^[A-Za-z]+\d+(?::[A-Za-z]+\d+)?$", ref):
        raise LOError(f"Can't read range '{ref}'. Use A1 notation like 'B2:D10' or 'Sheet1.B2:D10'.")
    return sheet_name, ref.upper()


def get_range(doc, ref, sheet=None):
    sname, a1 = split_range(ref, sheet)
    sh = get_sheet(doc, sname)
    return sh, sh.getCellRangeByName(a1)


def range_name(rng):
    a = rng.RangeAddress
    tl, br = addr_name(a.StartColumn, a.StartRow), addr_name(a.EndColumn, a.EndRow)
    return tl if tl == br else f"{tl}:{br}"


def used_range(sheet):
    cur = sheet.createCursor()
    cur.gotoStartOfUsedArea(False)
    cur.gotoEndOfUsedArea(True)
    return cur


def normalize_formula(f):
    """Accept Excel-style formulas: argument commas -> ';' and Sheet!A1 -> Sheet.A1.
    LibreOffice's API grammar never has a bare ',' outside a string, so this is safe."""
    out, i, quote = [], 0, None
    while i < len(f):
        ch = f[i]
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == ",":
            out.append(";")
        elif ch == "!" and re.match(r"\$?[A-Za-z]{1,3}\$?\d", f[i + 1:]) and out and \
                (out[-1] == "'" or out[-1].isalnum() or out[-1] == "_"):
            out.append(".")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def border_line(width=26, color=0):
    bl = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    bl.LineWidth = width
    bl.OuterLineWidth = width
    bl.Color = color
    return bl


def register(mcp):

    @mcp.tool(annotations=READ)
    @tool_errors
    def list_sheets(doc: str | None = None) -> dict:
        """List the sheets of a Calc document with each one's used range."""
        d = lo.get_doc(doc, "calc")
        active = d.CurrentController.ActiveSheet.Name
        out = []
        for name in d.Sheets.ElementNames:
            sh = d.Sheets.getByName(name)
            u = used_range(sh)
            out.append({"name": name, "used_range": range_name(u), "active": name == active})
        return {"sheets": out}

    @mcp.tool(annotations=READ)
    @tool_errors
    def get_used_range(sheet: str | None = None, doc: str | None = None) -> dict:
        """The block of cells that contains data on a sheet (default: active
        sheet), with its size. Read this before read_range."""
        d = lo.get_doc(doc, "calc")
        sh = get_sheet(d, sheet)
        u = used_range(sh)
        a = u.RangeAddress
        return {"sheet": sh.Name, "range": range_name(u),
                "rows": a.EndRow - a.StartRow + 1, "cols": a.EndColumn - a.StartColumn + 1}

    @mcp.tool(annotations=READ)
    @tool_errors
    def read_range(range: str, sheet: str | None = None, doc: str | None = None) -> dict:
        """Read cells as a 2-D array of values (numbers stay numbers, empty cells
        are ""), plus a map of the cells that hold formulas (address -> formula).
        Big ranges are cut to ~2000 cells; `next_range` says where to continue."""
        d = lo.get_doc(doc, "calc")
        sh, rng = get_range(d, range, sheet)
        a = rng.RangeAddress
        ncols = a.EndColumn - a.StartColumn + 1
        nrows = a.EndRow - a.StartRow + 1
        take = max(1, min(nrows, MAX_CELLS // ncols))
        out = {"sheet": sh.Name}
        if take < nrows:
            rng = sh.getCellRangeByPosition(a.StartColumn, a.StartRow, a.EndColumn, a.StartRow + take - 1)
            out["next_range"] = (f"{addr_name(a.StartColumn, a.StartRow + take)}:"
                                 f"{addr_name(a.EndColumn, a.EndRow)}")
        out["range"] = range_name(rng)
        out["values"] = [list(r) for r in rng.DataArray]
        formulas = {}
        for r, row in enumerate(rng.FormulaArray):
            for c, f in enumerate(row):
                if isinstance(f, str) and f.startswith("="):
                    formulas[addr_name(a.StartColumn + c, a.StartRow + r)] = f
        if formulas:
            out["formulas"] = formulas
        return out

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def write_range(start: str, values: list[list], sheet: str | None = None,
                    doc: str | None = None) -> dict:
        """Write a 2-D array of values starting at cell `start` (e.g. 'A1' or
        'Sheet2.B3'). Numbers stay numeric; strings starting with '=' become
        formulas with English function names; Excel-style commas and Sheet!A1
        references are accepted (=SUM(B2:B9), =IF(A1>2,"y","n")). null clears a
        cell. Cells whose formula fails are listed in `formula_errors`.
        One undo step."""
        d = lo.get_doc(doc, "calc")
        if not values or not any(values):
            raise LOError("values is empty.")
        sh, cell = get_range(d, start, sheet)
        a = cell.RangeAddress
        ncols = max(len(r) for r in values)
        rng = sh.getCellRangeByPosition(a.StartColumn, a.StartRow,
                                        a.StartColumn + ncols - 1, a.StartRow + len(values) - 1)
        data, formulas = [], []
        for r, row in enumerate(values):
            out = []
            for c in range(ncols):
                v = row[c] if c < len(row) else None
                if isinstance(v, str) and v.startswith("="):
                    formulas.append((c, r, normalize_formula(v)))
                    out.append("")
                elif isinstance(v, bool):
                    out.append(float(v))
                elif isinstance(v, (int, float)):
                    out.append(float(v))
                else:
                    out.append("" if v is None else str(v))
            data.append(tuple(out))
        with lo.undo_group(d, "write cells"):
            d.lockControllers()
            try:
                rng.DataArray = tuple(data)
                for c, r, f in formulas:
                    rng.getCellByPosition(c, r).Formula = f
            finally:
                d.unlockControllers()
        errors = {}
        for c, r, _ in formulas:
            cell = rng.getCellByPosition(c, r)
            if cell.getError():
                errors[addr_name(a.StartColumn + c, a.StartRow + r)] = f"Err:{cell.getError()}"
        res = {"sheet": sh.Name, "range": range_name(rng), "formulas": len(formulas)}
        if errors:
            res["formula_errors"] = errors
        return res

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def clear_range(range: str, what: str = "contents", sheet: str | None = None,
                    doc: str | None = None) -> dict:
        """Clear cells. what: contents (values, text, formulas) | formats | all.
        One undo step."""
        d = lo.get_doc(doc, "calc")
        _, rng = get_range(d, range, sheet)
        F = lambda n: uno.getConstantByName(f"com.sun.star.sheet.CellFlags.{n}")  # noqa: E731
        contents = F("VALUE") | F("DATETIME") | F("STRING") | F("FORMULA")
        formats = F("HARDATTR") | F("STYLES")
        flags = {"contents": contents, "formats": formats,
                 "all": contents | formats | F("ANNOTATION") | F("OBJECTS")}.get(what)
        if flags is None:
            raise LOError("what must be contents | formats | all")
        with lo.undo_group(d, "clear cells"):
            rng.clearContents(flags)
        return {"cleared": range_name(rng)}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def format_range(range: str, sheet: str | None = None,
                     number_format: str | None = None, bold: bool | None = None,
                     italic: bool | None = None, font_size: float | None = None,
                     font_color: str | None = None, background: str | None = None,
                     align: str | None = None, wrap: bool | None = None,
                     borders: bool | None = None, column_width_cm: float | None = None,
                     autofit_columns: bool = False, doc: str | None = None) -> dict:
        """Format cells. number_format is a format code such as '0.00', '#,##0',
        '0%', '[$$-409]#,##0.00', 'YYYY-MM-DD'. Colours are '#RRGGBB' (background
        'none' clears). align: left | center | right. borders=true draws thin
        lines around and inside the range. One undo step."""
        d = lo.get_doc(doc, "calc")
        _, rng = get_range(d, range, sheet)
        with lo.undo_group(d, "format cells"):
            if number_format:
                loc = uno.createUnoStruct("com.sun.star.lang.Locale")
                loc.Language, loc.Country = "en", "US"
                nf = d.NumberFormats
                key = nf.queryKey(number_format, loc, False)
                if key == -1:
                    key = nf.addNew(number_format, loc)
                rng.NumberFormat = key
            if bold is not None:
                rng.CharWeight = BOLD if bold else NORMAL_WEIGHT
            if italic is not None:
                rng.CharPosture = ITALIC if italic else UPRIGHT
            if font_size:
                rng.CharHeight = float(font_size)
            if font_color:
                rng.CharColor = lo.parse_color(font_color)
            if background:
                if background == "none":
                    rng.IsCellBackgroundTransparent = True
                else:
                    rng.CellBackColor = lo.parse_color(background)
            if align:
                names = {"left": "LEFT", "center": "CENTER", "right": "RIGHT"}
                if align not in names:
                    raise LOError("align must be left | center | right")
                rng.HoriJustify = uno.Enum("com.sun.star.table.CellHoriJustify", names[align])
            if wrap is not None:
                rng.IsTextWrapped = bool(wrap)
            if borders is not None:
                tb = rng.TableBorder2
                line = border_line() if borders else border_line(0)
                for side in ("TopLine", "BottomLine", "LeftLine", "RightLine",
                             "HorizontalLine", "VerticalLine"):
                    setattr(tb, side, line)
                    setattr(tb, "Is" + side + "Valid", True)
                rng.TableBorder2 = tb
            if column_width_cm:
                rng.Columns.Width = int(column_width_cm * 1000)
            if autofit_columns:
                rng.Columns.OptimalWidth = True
        return {"formatted": range_name(rng)}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def manage_sheet(action: str, name: str, new_name: str | None = None,
                     position: int | None = None, doc: str | None = None) -> dict:
        """Sheet operations. action: add (new sheet `name` at `position`, default
        last) | rename (to `new_name`) | activate (show it) | delete."""
        d = lo.get_doc(doc, "calc")
        sheets = d.Sheets
        if action not in ("add", "rename", "activate", "delete"):
            raise LOError("action must be add | rename | activate | delete")
        if action == "activate":
            d.CurrentController.ActiveSheet = get_sheet(d, name)
            return {"sheets": list(sheets.ElementNames)}
        with lo.undo_group(d, f"{action} sheet"):
            if action == "add":
                if sheets.hasByName(name):
                    raise LOError(f"Sheet '{name}' already exists.")
                sheets.insertNewByName(name, sheets.Count if position is None else position)
            elif action == "rename":
                if not new_name:
                    raise LOError("rename needs new_name.")
                get_sheet(d, name).Name = new_name
            else:
                get_sheet(d, name)
                if sheets.Count == 1:
                    raise LOError("Can't delete the only sheet.")
                sheets.removeByName(name)
        return {"sheets": list(sheets.ElementNames)}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def sort_range(range: str, by: str, ascending: bool = True, has_header: bool = True,
                   sheet: str | None = None, doc: str | None = None) -> dict:
        """Sort the rows of a range by one column. `by` is a column letter ('C')
        on the sheet. has_header keeps the first row in place. One undo step."""
        d = lo.get_doc(doc, "calc")
        _, rng = get_range(d, range, sheet)
        a = rng.RangeAddress
        col = 0
        for ch in by.strip().upper():
            col = col * 26 + ord(ch) - 64
        field = col - 1 - a.StartColumn
        if not 0 <= field <= a.EndColumn - a.StartColumn:
            raise LOError(f"Column {by} is outside {range_name(rng)}.")
        sf = uno.createUnoStruct("com.sun.star.table.TableSortField")
        sf.Field, sf.IsAscending = field, ascending
        desc = [*lo.props(ContainsHeader=has_header)]
        fields = lo.props(SortFields=None)[0]
        fields.Value = uno.Any("[]com.sun.star.table.TableSortField", (sf,))
        desc.append(fields)
        with lo.undo_group(d, "sort"):
            uno.invoke(rng, "sort", (tuple(desc),))
        return {"sorted": range_name(rng), "by": by.upper()}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def insert_chart(data_range: str, chart_type: str = "column", title: str | None = None,
                     anchor: str | None = None, width_cm: float = 16, height_cm: float = 9,
                     first_row_is_header: bool = True, first_col_is_labels: bool = True,
                     name: str | None = None, sheet: str | None = None,
                     doc: str | None = None) -> dict:
        """Insert a chart of `data_range`. chart_type: column | bar | line | area |
        pie | scatter. Placed with its top-left at cell `anchor` (default: two
        columns right of the data)."""
        d = lo.get_doc(doc, "calc")
        if chart_type not in CHART_TYPES:
            raise LOError(f"chart_type must be one of {', '.join(CHART_TYPES)}")
        sh, rng = get_range(d, data_range, sheet)
        a = rng.RangeAddress
        anchor_cell = (sh.getCellRangeByName(split_range(anchor)[1]) if anchor
                       else sh.getCellByPosition(a.EndColumn + 2, a.StartRow))
        rect = uno.createUnoStruct("com.sun.star.awt.Rectangle")
        rect.X, rect.Y = anchor_cell.Position.X, anchor_cell.Position.Y
        rect.Width, rect.Height = int(width_cm * 1000), int(height_cm * 1000)
        charts = sh.Charts
        name = name or f"Chart{charts.Count + 1}"
        while charts.hasByName(name):
            name += "_"
        with lo.undo_group(d, "insert chart"):
            charts.addNewByName(name, rect, (a,), first_row_is_header, first_col_is_labels)
            chart = charts.getByName(name).EmbeddedObject
            service, extra = CHART_TYPES[chart_type]
            diagram = chart.createInstance(service)
            chart.setDiagram(diagram)
            for k, v in extra.items():
                setattr(chart.Diagram, k, v)
            if title:
                chart.HasMainTitle = True
                chart.Title.String = title
        return {"chart": name, "type": chart_type, "data": range_name(rng)}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def recalculate(doc: str | None = None) -> dict:
        """Recalculate every formula in a Calc document."""
        d = lo.get_doc(doc, "calc")
        d.calculateAll()
        return {"recalculated": True}
