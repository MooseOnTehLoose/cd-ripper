#!/bin/sh
# Build CD Ripper as a Flatpak and install it for the current user.
#   ./flatpak/build.sh           build + install
#   ./flatpak/build.sh bundle    also write cd-ripper.flatpak (a single installable file)
# Needs: flatpak install --user flathub org.gnome.Sdk//50 org.gnome.Platform//50 org.flatpak.Builder
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
if command -v flatpak-builder >/dev/null; then FB=flatpak-builder; else FB="flatpak run org.flatpak.Builder"; fi
$FB --user --install --force-clean --disable-rofiles-fuse --repo=repo build-dir io.github.MooseOnTehLoose.CDRipper.yml
if [ "$1" = bundle ]; then
  flatpak build-bundle repo "$HERE/../cd-ripper.flatpak" io.github.MooseOnTehLoose.CDRipper \
    --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo
  echo "Wrote $(cd "$HERE/.." && pwd)/cd-ripper.flatpak"
fi
echo "Run with: flatpak run io.github.MooseOnTehLoose.CDRipper"
