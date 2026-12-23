"""Impress and Draw tools. Slides (Impress) and pages (Draw) are addressed by
0-based index, as list_slides shows. Positions and sizes are in centimetres.
Draw pages have no layouts, placeholders or speaker notes."""
import os

import uno

import lo_conn as lo
from lo_conn import LOError, tool_errors
from tools_common import EDIT, READ, RISKY

LAYOUTS = {"title": 0, "title_content": 1, "title_two_content": 3,
           "title_only": 19, "blank": 20, "centered_text": 32}
LAYOUT_NAMES = {v: k for k, v in LAYOUTS.items()}
P = "com.sun.star.presentation."
SLIDES = ("impress", "draw")


def cm(v):
    return int(round(v * 1000))


def to_cm(v):
    return round(v / 1000, 2)


def get_slide(doc, index):
    pages = doc.DrawPages
    if not 0 <= index < pages.Count:
        raise LOError(f"Slide {index} doesn't exist (0-{pages.Count - 1}).")
    return pages.getByIndex(index)


def shapes(page):
    return [page.getByIndex(i) for i in range(page.Count)]


def kind(shape):
    return shape.ShapeType.rsplit(".", 1)[-1]


def placeholder(page, *types):
    return [s for s in shapes(page) if s.ShapeType in tuple(P + t for t in types)]


def set_outline_text(shape, text):
    """Set body text; leading tabs or each 2 spaces of indentation = one deeper level."""
    lines, levels = [], []
    for line in text.split("\n"):
        stripped = line.lstrip("\t ")
        indent = line[:len(line) - len(stripped)]
        levels.append(min(indent.count("\t") + indent.count(" ") // 2, 8))
        lines.append(stripped)
    shape.String = "\n".join(lines)
    if any(levels):
        enum = shape.Text.createEnumeration()
        for lvl in levels:
            if not enum.hasMoreElements():
                break
            enum.nextElement().NumberingLevel = lvl


def notes_shape(page):
    try:
        notes_page = page.NotesPage
    except Exception:            # Draw pages have no notes
        return None
    for s in shapes(notes_page):
        if s.ShapeType == P + "NotesShape":
            return s
    return None


def _layout(page):
    try:
        return LAYOUT_NAMES.get(page.Layout, page.Layout)
    except Exception:
        return None


def slide_summary(i, page):
    title = placeholder(page, "TitleTextShape")
    notes = notes_shape(page)
    return {"i": i, "name": page.Name,
            "title": title[0].String if title else None,
            "layout": _layout(page),
            "shapes": page.Count,
            "has_notes": bool(notes and notes.String.strip())}


def register(mcp):

    @mcp.tool(annotations=READ)
    @tool_errors
    def list_slides(doc: str | None = None) -> dict:
        """List the slides of an Impress document: index, title, layout, shape
        count, whether it has speaker notes, plus the slide size in cm."""
        d = lo.get_doc(doc, SLIDES)
        pages = d.DrawPages
        first = pages.getByIndex(0)
        return {"slide_size_cm": [to_cm(first.Width), to_cm(first.Height)],
                "slides": [slide_summary(i, pages.getByIndex(i)) for i in range(pages.Count)]}

    @mcp.tool(annotations=READ)
    @tool_errors
    def read_slide(index: int, doc: str | None = None) -> dict:
        """Everything on one slide: each shape's index, type, text, position and
        size (cm), whether it is an empty placeholder, plus the speaker notes."""
        d = lo.get_doc(doc, SLIDES)
        page = get_slide(d, index)
        out = []
        for i, s in enumerate(shapes(page)):
            item = {"shape": i, "type": kind(s), "name": s.Name,
                    "x": to_cm(s.Position.X), "y": to_cm(s.Position.Y),
                    "w": to_cm(s.Size.Width), "h": to_cm(s.Size.Height)}
            try:
                item["text"] = s.String
            except Exception:
                pass
            try:
                if s.IsEmptyPresentationObject:
                    item["empty_placeholder"] = True
            except Exception:
                pass
            out.append(item)
        n = notes_shape(page)
        return {"slide": slide_summary(index, page), "shapes": out,
                "notes": n.String if n else None}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def add_slide(layout: str = "title_content", title: str | None = None,
                  body: str | None = None, notes: str | None = None,
                  after: int | None = None, doc: str | None = None) -> dict:
        """Add a slide (Impress) or page (Draw) after `after` (default: at the end).
        Impress layout: title |
        title_content | title_two_content | title_only | blank | centered_text.
        `body` lines become bullets; indent a line with a tab or two spaces per
        level for sub-bullets. In title layout `body` is the subtitle; in
        title_two_content separate the two columns with a line '---'.
        One undo step."""
        d = lo.get_doc(doc, SLIDES)
        if layout not in LAYOUTS:
            raise LOError(f"layout must be one of {', '.join(LAYOUTS)}")
        pages = d.DrawPages
        after = pages.Count - 1 if after is None else after
        get_slide(d, after)
        draw = lo.doc_kind(d) == "draw"
        if draw and (title or body or notes):
            raise LOError("Draw pages have no title/body placeholders or notes; add the page, "
                          "then use add_text_box.")
        with lo.undo_group(d, "add slide"):
            page = pages.insertNewByIndex(after)
            if not draw:
                page.Layout = LAYOUTS[layout]
            _fill(page, title, body)
            if notes is not None:
                notes_shape(page).String = notes
        index = next(i for i in range(pages.Count) if pages.getByIndex(i) == page)
        return {"slide": index, "slides": pages.Count}

    def _fill(page, title, body):
        if title is not None:
            t = placeholder(page, "TitleTextShape")
            if not t:
                raise LOError("This slide's layout has no title placeholder.")
            t[0].String = title
        if body is not None:
            parts = [p.strip("\n") for p in body.split("\n---\n")]
            targets = sorted(placeholder(page, "OutlinerShape", "SubtitleShape"),
                             key=lambda s: s.Position.X)
            if not targets:
                raise LOError("This slide's layout has no body placeholder; use add_text_box.")
            if len(parts) > len(targets):
                parts = parts[:len(targets) - 1] + ["\n".join(parts[len(targets) - 1:])]
            for shape, text in zip(targets, parts):
                if shape.ShapeType == P + "SubtitleShape":
                    shape.String = text
                else:
                    set_outline_text(shape, text)

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def set_slide_text(index: int, title: str | None = None, body: str | None = None,
                       shape: int | None = None, text: str | None = None,
                       doc: str | None = None) -> dict:
        """Change text on a slide: `title` and/or `body` fill the layout's
        placeholders (same rules as add_slide); or give `shape` (index from
        read_slide) and `text` to set any one shape's text. One undo step."""
        d = lo.get_doc(doc, SLIDES)
        page = get_slide(d, index)
        with lo.undo_group(d, "slide text"):
            _fill(page, title, body)
            if shape is not None:
                if text is None:
                    raise LOError("`shape` needs `text`.")
                if not 0 <= shape < page.Count:
                    raise LOError(f"Shape {shape} doesn't exist (0-{page.Count - 1}).")
                target = page.getByIndex(shape)
                if target.ShapeType == P + "OutlinerShape":
                    set_outline_text(target, text)
                else:
                    target.String = text
        return {"slide": index}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def set_notes(index: int, notes: str, doc: str | None = None) -> dict:
        """Replace the speaker notes of a slide."""
        d = lo.get_doc(doc, SLIDES)
        n = notes_shape(get_slide(d, index))
        if n is None:
            raise LOError("This page has no speaker notes (Draw pages don't have them).")
        with lo.undo_group(d, "notes"):
            n.String = notes
        return {"slide": index}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def add_text_box(index: int, text: str, x: float, y: float, width: float,
                     height: float = 2.0, font_size: float | None = None,
                     doc: str | None = None) -> dict:
        """Add a free text box to a slide at x,y with the given size (cm; the
        height grows to fit the text). One undo step."""
        d = lo.get_doc(doc, SLIDES)
        page = get_slide(d, index)
        with lo.undo_group(d, "text box"):
            s = d.createInstance("com.sun.star.drawing.TextShape")
            page.add(s)
            s.Position = uno.createUnoStruct("com.sun.star.awt.Point", cm(x), cm(y))
            s.Size = uno.createUnoStruct("com.sun.star.awt.Size", cm(width), cm(height))
            s.TextAutoGrowHeight = True
            s.String = text
            if font_size:
                s.CharHeight = float(font_size)
        return {"slide": index, "shape": page.Count - 1}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def add_image(index: int, path: str, x: float = 2, y: float = 4,
                  width: float | None = None, height: float | None = None,
                  doc: str | None = None) -> dict:
        """Place an image file (png/jpg/svg…) on a slide at x,y (cm). Give width
        or height (cm) and the other follows the image's aspect ratio; neither
        = 10 cm wide. One undo step."""
        d = lo.get_doc(doc, SLIDES)
        page = get_slide(d, index)
        full = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(full):
            raise LOError(f"No such file: {full}")
        gp = lo.create("com.sun.star.graphic.GraphicProvider")
        graphic = gp.queryGraphic(lo.props(URL=lo.to_url(full)))
        if graphic is None:
            raise LOError(f"LibreOffice can't read {full} as an image.")
        px = graphic.SizePixel
        ratio = (px.Height / px.Width) if px.Width else 0.75
        if width is None and height is None:
            width = 10.0
        if width is None:
            width = height / ratio
        if height is None:
            height = width * ratio
        with lo.undo_group(d, "image"):
            s = d.createInstance("com.sun.star.drawing.GraphicObjectShape")
            page.add(s)
            s.Graphic = graphic
            s.Position = uno.createUnoStruct("com.sun.star.awt.Point", cm(x), cm(y))
            s.Size = uno.createUnoStruct("com.sun.star.awt.Size", cm(width), cm(height))
        return {"slide": index, "shape": page.Count - 1,
                "size_cm": [round(width, 2), round(height, 2)]}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def duplicate_slide(index: int, doc: str | None = None) -> dict:
        """Copy a slide; the copy is inserted right after it."""
        d = lo.get_doc(doc, SLIDES)
        with lo.undo_group(d, "duplicate slide"):
            d.duplicate(get_slide(d, index))
        return {"slide": index + 1, "slides": d.DrawPages.Count}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def move_slide(index: int, to: int, doc: str | None = None) -> dict:
        """Move slide `index` so it ends up at position `to`. One undo step."""
        d = lo.get_doc(doc, SLIDES)
        pages = d.DrawPages
        page = get_slide(d, index)
        get_slide(d, to)
        if index == to:
            return {"slide": to}
        # The API has no reorder method; the Slide ▸ Move menu commands do it.
        # Their dispatch result reads "failure" even on success, so verify by position.
        ctl = d.CurrentController
        shown = ctl.getCurrentPage()
        helper = lo.create("com.sun.star.frame.DispatchHelper")
        frame = ctl.Frame
        pos = lambda: next(i for i in range(pages.Count) if pages.getByIndex(i) == page)  # noqa: E731
        with lo.undo_group(d, "move slide"):
            ctl.setCurrentPage(page)
            if to == 0:
                helper.executeDispatch(frame, ".uno:MovePageFirst", "", 0, ())
            elif to == pages.Count - 1:
                helper.executeDispatch(frame, ".uno:MovePageLast", "", 0, ())
            else:
                cmd = ".uno:MovePageUp" if to < index else ".uno:MovePageDown"
                for _ in range(abs(to - index)):
                    helper.executeDispatch(frame, cmd, "", 0, ())
        ctl.setCurrentPage(shown)
        now = pos()
        if now != to:
            raise LOError(f"Slide ended up at {now}, not {to}.")
        return {"slide": now}

    @mcp.tool(annotations=RISKY)
    @tool_errors
    def delete_slide(index: int, doc: str | None = None) -> dict:
        """Delete a slide (Ctrl+Z restores it)."""
        d = lo.get_doc(doc, SLIDES)
        pages = d.DrawPages
        if pages.Count == 1:
            raise LOError("Can't delete the only slide.")
        page = get_slide(d, index)
        with lo.undo_group(d, "delete slide"):
            pages.remove(page)
        return {"slides": pages.Count}
