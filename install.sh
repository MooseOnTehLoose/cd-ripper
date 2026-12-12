#!/bin/sh
# Install CD Ripper for the current user (no root needed).
# Installs: ~/.local/share/abcde-gui (app), ~/.local/bin/abcde-gui (launcher),
#           ~/.local/share/applications/abcde-gui.desktop (menu entry)
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
APPDIR="$HOME/.local/share/abcde-gui"
mkdir -p "$APPDIR" "$HOME/.local/bin" "$HOME/.local/share/applications"
rm -rf "$APPDIR/abcde_gui"
cp -r "$SRC/abcde_gui" "$APPDIR/"
cp "$SRC/abcde-gui" "$APPDIR/abcde-gui"
ln -sf "$APPDIR/abcde-gui" "$HOME/.local/bin/abcde-gui"
sed "s|@EXEC@|$APPDIR/abcde-gui|" "$SRC/abcde-gui.desktop" > "$HOME/.local/share/applications/io.github.MooseOnTehLoose.cd-ripper.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed. Launch 'CD Ripper' from your app grid, or run: abcde-gui"
for t in abcde cdparanoia cd-discid flac metaflac; do
  command -v "$t" >/dev/null || MISSING="$MISSING $t"
done
[ -n "$MISSING" ] && echo "Note: missing programs:$MISSING  ->  sudo apt install abcde cdparanoia cd-discid flac"
exit 0
