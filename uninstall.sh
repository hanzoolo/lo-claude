#!/usr/bin/env bash
# Remove lo-claude: the LibreOffice extension (listener), the MCP server
# registration, and any mcp__libreoffice__ permission entries. Close LibreOffice first.
set -euo pipefail

if pgrep -x 'soffice.bin|unopkg.bin' >/dev/null; then
  echo "LibreOffice is running. Close it and run this again." >&2
  exit 1
fi
# nothing LibreOffice-related is running (checked above), so a leftover lock is stale
rm -f ~/.config/libreoffice/4/.lock
unopkg remove local.lo-claude 2>/dev/null && echo "extension removed" || echo "extension not installed"
claude mcp remove --scope user libreoffice 2>/dev/null && echo "MCP server removed" || echo "MCP server not registered"
if jq -e '.permissions.allow // [] | any(startswith("mcp__libreoffice__"))' ~/.claude/settings.json >/dev/null; then
  mkdir -p ~/.claude/backups
  cp ~/.claude/settings.json ~/.claude/backups/settings.json."$(date +%F-%H%M%S)".bak
  tmp=$(mktemp)
  jq '.permissions.allow |= map(select(startswith("mcp__libreoffice__") | not))' \
    ~/.claude/settings.json > "$tmp" && mv "$tmp" ~/.claude/settings.json
  echo "permission entries removed"
fi
