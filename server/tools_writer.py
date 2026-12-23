"""Writer tools. Paragraphs are addressed by index in the body text, as returned
by get_outline / get_text (tables count as one element each)."""
import uno

import lo_conn as lo
from lo_conn import LOError, tool_errors
from tools_common import EDIT, READ

PARA_BREAK = uno.getConstantByName("com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK")
BOLD = uno.getConstantByName("com.sun.star.awt.FontWeight.BOLD")
NORMAL_WEIGHT = uno.getConstantByName("com.sun.star.awt.FontWeight.NORMAL")
ITALIC = uno.Enum("com.sun.star.awt.FontSlant", "ITALIC")
UPRIGHT = uno.Enum("com.sun.star.awt.FontSlant", "NONE")
UL_SINGLE = uno.getConstantByName("com.sun.star.awt.FontUnderline.SINGLE")
UL_NONE = uno.getConstantByName("com.sun.star.awt.FontUnderline.NONE")
ST_SINGLE = uno.getConstantByName("com.sun.star.awt.FontStrikeout.SINGLE")
ST_NONE = uno.getConstantByName("com.sun.star.awt.FontStrikeout.NONE")


def elements(doc):
    """Top-level body elements: paragraphs and tables, in order."""
    out = []
    enum = doc.Text.createEnumeration()
    while enum.hasMoreElements():
        out.append(enum.nextElement())
    return out


def is_table(el):
    return el.supportsService("com.sun.star.text.TextTable")


def describe(i, el, with_text=True):
    if is_table(el):
        return {"i": i, "type": "table", "name": el.Name,
                "rows": el.Rows.Count, "cols": el.Columns.Count}
    d = {"i": i, "style": el.ParaStyleName}
    if el.OutlineLevel:
        d["level"] = el.OutlineLevel
    if with_text:
        d["text"] = el.getString()
    return d


def get_para(doc, i, els=None):
    els = els if els is not None else elements(doc)
    if not 0 <= i < len(els):
        raise LOError(f"Paragraph {i} doesn't exist (document has {len(els)} elements, 0-{len(els) - 1}).")
    if is_table(els[i]):
        raise LOError(f"Element {i} is a table, not a paragraph.")
    return els[i]


def resolve_style(doc, name):
    """Accept a paragraph style's programmatic or displayed name."""
    styles = doc.StyleFamilies.getByName("ParagraphStyles")
    if styles.hasByName(name):
        return name
    for n in styles.ElementNames:
        if styles.getByName(n).DisplayName.lower() == name.lower():
            return n
    raise LOError(f"No paragraph style '{name}'. Use list_styles.")


def insert_lines(text_obj, cursor, text, style=None, break_first=False):
    lines = text.split("\n")
    for k, line in enumerate(lines):
        if k > 0 or break_first:
            text_obj.insertControlCharacter(cursor, PARA_BREAK, False)
        text_obj.insertString(cursor, line, False)
        if style:
            cursor.ParaStyleName = style
    return len(lines)


def search_ranges(doc, match, regex=False, match_case=False, whole_words=False):
    desc = doc.createSearchDescriptor()
    desc.SearchString = match
    desc.SearchRegularExpression = regex
    desc.SearchCaseSensitive = match_case
    desc.SearchWords = whole_words
    found = doc.findAll(desc)
    return [found.getByIndex(i) for i in range(found.getCount())]


def register(mcp):

    @mcp.tool(annotations=READ)
    @tool_errors
    def get_outline(doc: str | None = None) -> dict:
        """Cheap overview of a Writer document: its headings (with paragraph index
        and level), tables, and counts. Read this before get_text on a long document."""
        d = lo.get_doc(doc, "writer")
        els = elements(d)
        items = []
        for i, el in enumerate(els):
            if is_table(el):
                items.append(describe(i, el))
            elif el.OutlineLevel:
                items.append({"i": i, "level": el.OutlineLevel, "text": el.getString()[:200]})
        out = {"elements": len(els), "outline": items, "track_changes": bool(d.RecordChanges)}
        for p in ("WordCount", "CharacterCount"):
            try:
                out[p[0].lower() + p[1:]] = d.getPropertyValue(p)
            except Exception:
                pass
        return out

    @mcp.tool(annotations=READ)
    @tool_errors
    def get_text(start: int = 0, count: int = 100, max_chars: int = 20000,
                 doc: str | None = None) -> dict:
        """Read Writer body paragraphs from index `start`, each with its index, style
        and outline level. Stops at `count` paragraphs or `max_chars`; if more remain,
        `next_start` tells you where to continue."""
        d = lo.get_doc(doc, "writer")
        els = elements(d)
        out, used, i = [], 0, start
        while i < len(els) and len(out) < count:
            item = describe(i, els[i])
            used += len(item.get("text", ""))
            if used > max_chars and out:
                break
            out.append(item)
            i += 1
        res = {"paragraphs": out, "total": len(els)}
        if i < len(els):
            res["next_start"] = i
        return res

    @mcp.tool(annotations=READ)
    @tool_errors
    def find_text(find: str, regex: bool = False, match_case: bool = False,
                  whole_words: bool = False, limit: int = 50, doc: str | None = None) -> dict:
        """Find occurrences of text (or an ICU regular expression) in a Writer
        document. Returns the count and the matched strings."""
        d = lo.get_doc(doc, "writer")
        found = search_ranges(d, find, regex, match_case, whole_words)
        return {"count": len(found), "matches": [r.getString() for r in found[:limit]]}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def insert_text(text: str, at: str = "end", paragraph: int | None = None,
                    style: str | None = None, doc: str | None = None) -> dict:
        """Insert text into a Writer document. Each '\\n' starts a new paragraph.
        at: 'end' (new paragraphs at the end), 'after_paragraph' / 'before_paragraph'
        (new paragraphs next to `paragraph`), or 'cursor' (inline at the user's text
        cursor). `style` sets the paragraph style of inserted paragraphs, e.g.
        'Heading 2', 'Body Text', 'List Bullet'. One undo step."""
        d = lo.get_doc(doc, "writer")
        style = resolve_style(d, style) if style else None
        body = d.Text
        with lo.undo_group(d, "insert text"):
            if at == "end":
                els = elements(d)
                last = els[-1] if els else None
                empty = last is not None and not is_table(last) and last.getString() == ""
                cur = body.createTextCursor()
                cur.gotoEnd(False)
                n = insert_lines(body, cur, text, style, break_first=not empty)
            elif at in ("after_paragraph", "before_paragraph"):
                if paragraph is None:
                    raise LOError(f"at='{at}' needs `paragraph`.")
                p = get_para(d, paragraph)
                if at == "after_paragraph":
                    cur = body.createTextCursorByRange(p.End)
                    n = insert_lines(body, cur, text, style, break_first=True)
                else:
                    cur = body.createTextCursorByRange(p.Start)
                    n = insert_lines(body, cur, text, style)
                    body.insertControlCharacter(cur, PARA_BREAK, False)
            elif at == "cursor":
                vc = d.CurrentController.ViewCursor
                n = insert_lines(vc.Text, vc, text, style)
            else:
                raise LOError("at must be end | after_paragraph | before_paragraph | cursor")
        return {"inserted_paragraphs": n}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def set_paragraph_text(paragraph: int, text: str, doc: str | None = None) -> dict:
        """Replace the whole text of one paragraph, keeping its style. One undo step."""
        d = lo.get_doc(doc, "writer")
        p = get_para(d, paragraph)
        with lo.undo_group(d, "edit paragraph"):
            p.setString(text)
        return {"paragraph": paragraph}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def delete_paragraphs(start: int, end: int | None = None, doc: str | None = None) -> dict:
        """Delete paragraphs start..end (inclusive; tables in the range are deleted
        too). One undo step."""
        d = lo.get_doc(doc, "writer")
        els = elements(d)
        end = start if end is None else end
        if not (0 <= start <= end < len(els)):
            raise LOError(f"Range {start}-{end} is outside 0-{len(els) - 1}.")
        with lo.undo_group(d, "delete paragraphs"):
            for el in reversed(els[start:end + 1]):
                if is_table(el):
                    el.dispose()
                    continue
                cur = d.Text.createTextCursorByRange(el.Start)
                cur.gotoEndOfParagraph(True)
                # take the paragraph break with it: the one after, or (last paragraph) the one before
                if not cur.goRight(1, True):
                    cur = d.Text.createTextCursorByRange(el.End)
                    cur.gotoStartOfParagraph(True)
                    cur.goLeft(1, True)
                cur.setString("")
        return {"deleted": end - start + 1}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def find_replace(find: str, replace: str, regex: bool = False, match_case: bool = False,
                     whole_words: bool = False, doc: str | None = None) -> dict:
        """Replace every occurrence of `find` with `replace` in a Writer document. With regex=true, `find`
        is an ICU regular expression and `replace` can use $1, $2… One undo step;
        recorded as tracked changes if track changes is on."""
        d = lo.get_doc(doc, "writer")
        desc = d.createReplaceDescriptor()
        desc.SearchString, desc.ReplaceString = find, replace
        desc.SearchRegularExpression = regex
        desc.SearchCaseSensitive = match_case
        desc.SearchWords = whole_words
        with lo.undo_group(d, "find & replace"):
            n = d.replaceAll(desc)
        return {"replaced": n}

    @mcp.tool(annotations=READ)
    @tool_errors
    def list_styles(family: str = "paragraph", used_only: bool = True,
                    doc: str | None = None) -> dict:
        """List style names in a Writer document. family: paragraph | character |
        page | list. used_only=false lists every available style."""
        d = lo.get_doc(doc, "writer")
        fam = {"paragraph": "ParagraphStyles", "character": "CharacterStyles",
               "page": "PageStyles", "list": "NumberingStyles"}.get(family)
        if not fam:
            raise LOError("family must be paragraph | character | page | list")
        styles = d.StyleFamilies.getByName(fam)
        names = []
        for n in styles.ElementNames:
            s = styles.getByName(n)
            if used_only and not s.isInUse():
                continue
            names.append(s.DisplayName)
        return {"family": family, "styles": sorted(names)}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def set_paragraph_style(style: str, start: int, end: int | None = None,
                            doc: str | None = None) -> dict:
        """Apply a paragraph style (e.g. 'Heading 1', 'Body Text', 'Quotations',
        'List Bullet') to paragraphs start..end inclusive. One undo step."""
        d = lo.get_doc(doc, "writer")
        name = resolve_style(d, style)
        els = elements(d)
        end = start if end is None else end
        with lo.undo_group(d, "paragraph style"):
            n = 0
            for i in range(start, end + 1):
                p = get_para(d, i, els)
                p.ParaStyleName = name
                n += 1
        return {"styled": n, "style": name}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def format_text(find: str | None = None, start: int | None = None, end: int | None = None,
                    regex: bool = False, match_case: bool = False,
                    bold: bool | None = None, italic: bool | None = None,
                    underline: bool | None = None, strikethrough: bool | None = None,
                    font: str | None = None, size: float | None = None,
                    color: str | None = None, highlight: str | None = None,
                    align: str | None = None, doc: str | None = None) -> dict:
        """Direct formatting in Writer. Target either every occurrence of `find`
        (text or regex) or paragraphs `start`..`end`. Options left out are
        unchanged. color/highlight are '#RRGGBB' (highlight 'none' clears it).
        align (paragraph targets only): left | center | right | justify.
        Prefer set_paragraph_style for headings and body text. One undo step."""
        d = lo.get_doc(doc, "writer")
        if find:
            ranges = search_ranges(d, find, regex, match_case)
        elif start is not None:
            els = elements(d)
            ranges = [get_para(d, i, els) for i in range(start, (start if end is None else end) + 1)]
        else:
            raise LOError("Give `find` or `start`.")
        if not ranges:
            return {"formatted": 0}
        aligns = {"left": "LEFT", "center": "CENTER", "right": "RIGHT", "justify": "BLOCK"}
        if align and (find or align not in aligns):
            raise LOError("align needs paragraph targets and one of left|center|right|justify.")
        with lo.undo_group(d, "format text"):
            for r in ranges:
                if bold is not None:
                    r.CharWeight = BOLD if bold else NORMAL_WEIGHT
                if italic is not None:
                    r.CharPosture = ITALIC if italic else UPRIGHT
                if underline is not None:
                    r.CharUnderline = UL_SINGLE if underline else UL_NONE
                if strikethrough is not None:
                    r.CharStrikeout = ST_SINGLE if strikethrough else ST_NONE
                if font:
                    r.CharFontName = font
                if size:
                    r.CharHeight = float(size)
                if color:
                    r.CharColor = lo.parse_color(color)
                if highlight:
                    r.CharBackColor = -1 if highlight == "none" else lo.parse_color(highlight)
                if align:
                    r.ParaAdjust = uno.Enum("com.sun.star.style.ParagraphAdjust", aligns[align])
        return {"formatted": len(ranges)}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def insert_table(rows: list[list], after_paragraph: int | None = None,
                     header: bool = True, doc: str | None = None) -> dict:
        """Insert a table filled with `rows` (list of rows; numbers stay numeric).
        Placed after paragraph `after_paragraph`, or at the end. With header=true
        the first row uses the table heading style. One undo step."""
        d = lo.get_doc(doc, "writer")
        if not rows or not any(rows):
            raise LOError("rows is empty.")
        ncols = max(len(r) for r in rows)
        body = d.Text
        with lo.undo_group(d, "insert table"):
            table = d.createInstance("com.sun.star.text.TextTable")
            table.initialize(len(rows), ncols)
            if after_paragraph is None:
                cur = body.createTextCursor()
                cur.gotoEnd(False)
            else:
                cur = body.createTextCursorByRange(get_para(d, after_paragraph).End)
            body.insertTextContent(cur, table, False)
            table.RepeatHeadline = header
            for r, row in enumerate(rows):
                for c in range(ncols):
                    val = row[c] if c < len(row) else ""
                    cell = table.getCellByPosition(c, r)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        cell.setValue(val)
                    else:
                        cell.setString("" if val is None else str(val))
                    if header and r == 0:
                        cur_c = cell.createTextCursor()
                        cur_c.ParaStyleName = resolve_style(d, "Table Heading")
        return {"table": table.Name, "rows": len(rows), "cols": ncols}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def add_comment(find: str, comment: str, occurrence: int = 1, author: str = "Claude",
                    doc: str | None = None) -> dict:
        """Attach a review comment (margin note) to the `occurrence`-th occurrence of
        `find` in a Writer document. The text itself is not changed."""
        d = lo.get_doc(doc, "writer")
        # findAll() ranges are refused as comment anchors ("no SwTextAttr inserted?");
        # findFirst/findNext ranges, turned into a cursor, work.
        sd = d.createSearchDescriptor()
        sd.SearchString, sd.SearchCaseSensitive = find, True
        rng, n = d.findFirst(sd), 1
        while rng is not None and n < occurrence:
            rng, n = d.findNext(rng.End, sd), n + 1
        if rng is None:
            raise LOError(f"'{find}' doesn't occur {occurrence} time(s).")
        with lo.undo_group(d, "comment"):
            ann = d.createInstance("com.sun.star.text.textfield.Annotation")
            ann.Author = author
            ann.Content = comment
            cur = rng.Text.createTextCursorByRange(rng)
            cur.Text.insertTextContent(cur, ann, True)
        return {"commented": rng.getString()}

    @mcp.tool(annotations=READ)
    @tool_errors
    def list_comments(doc: str | None = None) -> dict:
        """List review comments in a Writer document: author, text, and the text
        they are attached to."""
        d = lo.get_doc(doc, "writer")
        out = []
        enum = d.TextFields.createEnumeration()
        while enum.hasMoreElements():
            f = enum.nextElement()
            if f.supportsService("com.sun.star.text.textfield.Annotation"):
                anchor = ""
                try:
                    anchor = f.Anchor.getString()
                except Exception:
                    pass
                out.append({"author": f.Author, "comment": f.Content, "anchor": anchor})
        return {"comments": out}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def set_track_changes(on: bool, doc: str | None = None) -> dict:
        """Turn Writer's track changes on/off. While on, Claude's edits appear as
        tracked changes the user can accept or reject (Edit ▸ Track Changes).
        Accept/reject all: dispatch_command('.uno:AcceptAllTrackedChanges' /
        '.uno:RejectAllTrackedChanges')."""
        d = lo.get_doc(doc, "writer")
        d.RecordChanges = bool(on)
        return {"track_changes": bool(d.RecordChanges)}

    @mcp.tool(annotations=READ)
    @tool_errors
    def list_tracked_changes(doc: str | None = None) -> dict:
        """List tracked changes in a Writer document: type, author and text."""
        d = lo.get_doc(doc, "writer")
        out = []
        enum = d.Redlines.createEnumeration()
        while enum.hasMoreElements():
            r = enum.nextElement()
            item = {"type": r.RedlineType, "author": r.RedlineAuthor}
            try:
                item["text"] = r.getString()[:300]
            except Exception:
                pass
            out.append(item)
        return {"changes": out}
