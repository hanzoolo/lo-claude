#!/usr/bin/env bash
# Install lo-claude for the current user. Run it yourself (it changes your own
# LibreOffice profile and Claude Code config). Close LibreOffice first.
#
#   ./install.sh                 extension (listener) + register the MCP server
#   ./install.sh --allow-tools   also pre-allow the read/edit tools in
#                                ~/.claude/settings.json (save/export/close,
#                                dispatch_command, run_uno_script and
#                                delete_slide always ask)
#   ./uninstall.sh               undo all of it
set -euo pipefail
cd "$(dirname "$0")"

# read + reversible edit tools; one shared list with the panel (tools.txt)
mapfile -t ALLOW_TOOLS < <(grep -v -e '^#' -e '^$' tools.txt)

if pgrep -x 'soffice.bin|unopkg.bin' >/dev/null; then
  echo "LibreOffice is running. Close it (save your work) and run this again." >&2
  exit 1
fi
lock=~/.config/libreoffice/4/.lock
if [[ -e $lock ]]; then
  # nothing LibreOffice-related is running (checked above), so this lock is stale
  echo "Removing a stale LibreOffice lock file ($lock)."
  rm -f "$lock"
fi
python3 -c 'import uno, mcp' 2>/dev/null || {
  echo "Missing python modules: needs libreoffice (uno) and python-mcp." >&2; exit 1; }

echo "== LibreOffice extension (listener on pipe 'lo-claude')"
./build.sh
# Capture unopkg's output first: piping it into `grep -q` lets grep exit early, which
# kills unopkg with SIGPIPE before it removes its profile lock (~/.config/libreoffice/4/.lock).
installed=$(unopkg list 2>/dev/null || true)
if [[ "$installed" == *"Identifier: local.lo-claude"* ]]; then
  unopkg remove local.lo-claude
fi
unopkg add dist/lo-claude.oxt
installed=$(unopkg list 2>/dev/null || true)
grep -A1 'Identifier: local.lo-claude' <<< "$installed"

echo "== Claude Code MCP server 'libreoffice' (user scope)"
claude mcp remove --scope user libreoffice >/dev/null 2>&1 || true
claude mcp add --scope user libreoffice -- python3 "$PWD/server/lo_mcp.py"

if [[ "${1:-}" == "--allow-tools" ]]; then
  echo "== Pre-allowing ${#ALLOW_TOOLS[@]} read/edit tools in ~/.claude/settings.json"
  mkdir -p ~/.claude/backups
  cp ~/.claude/settings.json ~/.claude/backups/settings.json."$(date +%F-%H%M%S)".bak
  list=$(printf 'mcp__libreoffice__%s\n' "${ALLOW_TOOLS[@]}" | jq -R . | jq -s .)
  tmp=$(mktemp)
  jq --argjson add "$list" '.permissions.allow = ((.permissions.allow // []) + $add | unique)' \
    ~/.claude/settings.json > "$tmp" && mv "$tmp" ~/.claude/settings.json
fi

echo
echo "Done. Open any document: the [Claude] button, first on the top toolbar, opens the Claude"
echo "panel (also Ctrl+Alt+Space, or right-click > Ask Claude about this). For the full Claude Code"
echo "in a terminal, use the panel's [Claude Code] button."
echo "From the terminal: a NEW Claude Code session has the mcp__libreoffice__* tools."
