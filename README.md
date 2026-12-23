# lo-claude

**Claude Code inside LibreOffice.** An MCP server that lets Claude Code read and edit the documents open in your *running* LibreOffice (Writer, Calc, Impress, Draw, Math), plus a LibreOffice extension that adds a small Claude panel to the sidebar.

<p align="center">
  <img src="docs/screenshots/writer.png" width="49%" alt="The Claude panel fixing a paragraph in Writer">
  <img src="docs/screenshots/calc.png" width="49%" alt="The Claude panel adding totals and a chart in Calc">
</p>

*Part of [uyanArch](https://github.com/hanzoolo/uyanArch). Real LibreOffice windows with a sample document; a stand-in script plays Claude's part, so no model was called for the screenshots.*

## Why I made it

So Claude can work on the document I already have open in LibreOffice, instead of me copying text back and forth between the two.

## Two ways to use it

- **The Claude panel**, inside LibreOffice: a lean chat in the sidebar with only the current document type's tools (about 22k tokens of context per request), plus one-click actions (Proofread, Summarise, Rewrite… / Explain, Clean up, Totals, Chart). Open it with the **[✦ Claude]** toolbar button, the sidebar tab, **Ctrl+Alt+Space**, or right-click › *Ask Claude about this…*
- **Claude Code**, in a terminal: every Claude Code session gets the `mcp__libreoffice__*` tools. The panel's **Claude Code ↗** button opens one pointed at the current document, with one ongoing conversation per document.

## How it works

```
Claude Code ── stdio ──▶ server/lo_mcp.py ── UNO pipe "lo-claude" ──▶ your running LibreOffice
```

LibreOffice's remote-control API (**UNO**) can listen on a local pipe, and the extension switches that listener on. `lo_mcp.py` is an MCP server on one side and a UNO client on the other. The pipe is local and only your user can connect to it; it is not a network port.

## 49 tools in three layers

1. **Typed tools**, cheap and safe. *Any document:* list, open, new, close, selection, save, export PDF. *Writer:* outline, paged text, find, insert, edit paragraphs, find & replace (regex), styles, formatting, tables, comments, track changes. *Calc:* sheets, ranges, paged read (values + formulas), write, format, sort, charts. *Impress/Draw:* slides and pages, layouts, bullets, notes, text boxes, images. *Math:* formulas.
2. **`dispatch_command`**: any `.uno:` menu command.
3. **`run_uno_script`**: Python against the full API, with `describe_object` for read-only exploration.

## Safety model

- **One Ctrl+Z per Claude action.** Every edit is an undo group named "Claude: …".
- **Track changes** in Writer makes Claude's edits accept-or-reject.
- **Nothing reaches the disk** except `save_document` and `export_pdf`, which refuse to overwrite a file unless asked to.
- **You grant the permissions.** `./install.sh --allow-tools` pre-allows the read and reversible-edit tools listed in `tools.txt`. Save, export, close, `dispatch_command`, `run_uno_script` and `delete_slide` always ask.
- **Large documents are paged**: Writer by paragraph (about 20k characters), Calc at about 2,000 cells.

## Install

Needs `libreoffice-fresh` (or `-still`), `python-mcp`, and [Claude Code](https://docs.claude.com/en/docs/claude-code). No venv: the system Python has to see LibreOffice's `uno` module.

```sh
git clone https://github.com/hanzoolo/lo-claude && cd lo-claude
# close LibreOffice first
./install.sh                 # the extension + register the MCP server with Claude Code
./install.sh --allow-tools   # optional: also pre-allow the read/edit tools
./uninstall.sh               # undo all of it
```

Start a new Claude Code session afterwards, so it picks up the server.

## Tests

```sh
python3 tests/run_tests.py     # the server: 109 checks against a headless LibreOffice with its own profile
python3 tests/test_runner.py   # the panel's claude runner, no LibreOffice needed
python3 tests/run_gui.py       # panel, button and terminal on a private Xvfb display
```

## License

MIT, see [LICENSE](LICENSE).
