#!/bin/sh
# Build CD Ripper as a Flatpak from this working tree and install it for the current user.
#   ./flatpak/build.sh           build + install
#   ./flatpak/build.sh bundle    also write cd-ripper.flatpak (a single installable file)
# Needs: flatpak install --user flathub org.gnome.Sdk//51 org.gnome.Platform//51 org.flatpak.Builder
#
# The manifest builds the tagged release from GitHub (as Flathub does). This script
# writes a copy that uses the local folder instead, so uncommitted changes are built.
set -e
ID=io.github.MooseOnTehLoose.cd-ripper
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
python3 - "$ID.yml" local.yml <<'PY'
import sys
src, dst = sys.argv[1], sys.argv[2]
lines = open(src).read().split("\n")
# replace the last module's sources (the app itself) with the local directory
i = max(n for n, l in enumerate(lines) if l.strip() == "sources:")
out = lines[:i + 1] + ["      - type: dir", "        path: ..", "        skip:",
       "          - flatpak/.flatpak-builder", "          - flatpak/build-dir",
       "          - flatpak/repo", "          - flatpak/local.yml", "          - cd-ripper.flatpak", ""]
open(dst, "w").write("\n".join(out))
PY
if command -v flatpak-builder >/dev/null; then FB=flatpak-builder; else FB="flatpak run org.flatpak.Builder"; fi
$FB --user --install --force-clean --disable-rofiles-fuse --repo=repo build-dir local.yml
rm -f local.yml
if [ "$1" = bundle ]; then
  flatpak build-bundle repo "$HERE/../cd-ripper.flatpak" $ID \
    --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo
  echo "Wrote $(cd "$HERE/.." && pwd)/cd-ripper.flatpak"
fi
echo "Run with: flatpak run $ID"
