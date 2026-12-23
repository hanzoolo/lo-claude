"""Math (formula) tools. A Math document is one formula written in LibreOffice
Math markup, e.g. `x = {-b +- sqrt{b^2 - 4ac}} over {2a}`."""
import lo_conn as lo
from lo_conn import LOError, tool_errors
from tools_common import EDIT, READ


def register(mcp):

    @mcp.tool(annotations=READ)
    @tool_errors
    def get_formula(doc: str | None = None) -> dict:
        """Read a Math document's formula (LibreOffice Math markup) and base font size."""
        d = lo.get_doc(doc, "math")
        return {"formula": d.Formula, "base_font_height": d.BaseFontHeight}

    @mcp.tool(annotations=EDIT)
    @tool_errors
    def set_formula(formula: str, base_font_height: int | None = None,
                    doc: str | None = None) -> dict:
        """Replace a Math document's formula. Use LibreOffice Math markup, not LaTeX:
        `a over b`, `sqrt{x}`, `x^2`, `sum from{i=1} to{n} i`, `int from a to b f(x) dx`,
        `%alpha`, `left( x right)`, `matrix{a # b ## c # d}`. Read it back with
        get_formula; if the markup is invalid LibreOffice shows an error marker."""
        d = lo.get_doc(doc, "math")
        if not formula.strip():
            raise LOError("formula is empty.")
        old = d.Formula
        d.Formula = formula
        if base_font_height:
            d.BaseFontHeight = int(base_font_height)
        return {"formula": d.Formula, "previous": old}
