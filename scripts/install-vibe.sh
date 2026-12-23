#!/bin/sh
# Copies the Mistral Vibe companion into Vibe's plugin directory, over the
# installed version. New Vibe sessions load it.
set -eu

SRC="$(cd "$(dirname "$0")/.." && pwd)/vibe"
DEST="${VIBE_HOME:-$HOME/.vibe}/plugins/ah-companion"

for f in plugin.json README.md hooks/vibe-ahc.py ai.mistral.vibe/hooks.toml; do
	mkdir -p "$DEST/$(dirname "$f")"
	install -m 0600 "$SRC/$f" "$DEST/$f"
done
printf '  vibe: installed %s\n' "$DEST"
