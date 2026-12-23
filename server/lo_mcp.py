#!/usr/bin/env python3
"""lo-claude: an MCP server that lets Claude Code read and edit the documents
open in a running LibreOffice, over a UNO pipe (LO_PIPE, default 'lo-claude')."""
import importlib
import os
import sys
import warnings

# pydantic-settings on Python 3.14 warns about an mcp forward reference; harmless.
warnings.filterwarnings("ignore", module="pydantic_settings")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP  # noqa: E402

INSTRUCTIONS = """\
These tools act on the LibreOffice instance the user has open on their desktop.
- Start with list_documents / get_active_document. Tools act on the active document
  unless `doc` (an id, title or path from list_documents) is given.
- Read cheaply first: get_outline (Writer), get_used_range (Calc), list_slides
  (Impress slides and Draw pages), get_formula (Math), then read just the part
  you need. Reads are paged.
- Prefer the typed tools. If none fits, use dispatch_command with a '.uno:' menu
  command; use run_uno_script (Python + UNO API, see describe_object) last.
- Every edit is one undo step labelled 'Claude: …', so the user can Ctrl+Z it.
  In Writer, set_track_changes(on) makes edits reviewable as tracked changes.
- Edits are not saved to disk until save_document is called; only save when asked.
"""

MODULES = ("tools_common", "tools_writer", "tools_calc", "tools_impress", "tools_math")


def build():
    mcp = FastMCP("libreoffice", instructions=INSTRUCTIONS, log_level="WARNING")
    for name in MODULES:
        try:
            mod = importlib.import_module(name)
        except ModuleNotFoundError as e:
            if e.name == name:
                continue        # app module not written yet
            raise
        mod.register(mcp)
    return mcp


if __name__ == "__main__":
    build().run()
