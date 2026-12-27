#!/bin/sh
# Copies the agy (Antigravity CLI) companion into agy's global plugin directory,
# over the installed version. agy sessions started afterwards load it.
set -eu

SRC="$(cd "$(dirname "$0")/.." && pwd)/agy"
DEST="$HOME/.gemini/config/plugins/ah-companion"

for f in plugin.json hooks.json README.md hooks/agy-ahc.py; do
	mkdir -p "$DEST/$(dirname "$f")"
	install -m 0644 "$SRC/$f" "$DEST/$f"
done
printf '  agy: installed %s\n' "$DEST"
