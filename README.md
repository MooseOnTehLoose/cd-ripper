# CD Ripper: a GUI for abcde

![CD Ripper](screenshots/main.png)

A GTK4/libadwaita front-end for [abcde](https://abcde.einval.com/) that rips
audio CDs without touching the command line, and makes tagging easy. Rip to
FLAC, ALAC, MP3, AAC, Ogg Vorbis, Opus or WAV.

## What it does

1. **Insert a CD.** The drive is watched, and the disc is read automatically.
2. **Metadata is looked up on MusicBrainz** by disc ID (with fuzzy TOC fallback).
   If several releases match, pick the right one from the *Release* dropdown, or
   use the search button to find it by artist/album.
3. **Edit anything** in the album fields and track list. Helpers:
   * *Title Case* tidies capitalisation (keeps “McCartney”, “USA”, small words).
   * *Album Artist → Tracks* copies the album artist to every track.
   * *Split “Artist – Title”* separates compilations typed as one field.
   * *Paste Track List…* takes text copied from a booklet or website and strips
     track numbers and times.
   * Changing the album artist updates tracks that matched it.
   * Press Enter in a title to jump to the next track.
   * Drag an image onto the cover, or use *Choose Image…*.
4. **Rip.** abcde rips (cdparanoia) and encodes to FLAC, which is converted if
   you chose another format (see *Formats*). Then every file gets full tags
   (album artist, disc n/N, label, catalog number, ISRC, MusicBrainz IDs,
   compilation flag), embedded cover art, ReplayGain, and a `cover.jpg`. Files
   are named from your template, e.g. `~/Music/Artist/Album/01 - Title.flac`
   (`1-01 - …` on multi-disc sets).

## Formats

Pick the format and quality in Preferences:

| Format | Quality options |
|---|---|
| FLAC (default) | lossless, compression level 0–8 |
| ALAC / Apple Lossless (.m4a) | lossless |
| MP3 | VBR V0 (default), VBR V2, CBR 320 kbps |
| AAC (.m4a) | 192, 256 (default), 320 kbps |
| Ogg Vorbis | quality 5, 6 (default), 8 |
| Opus | 128, 160 (default), 192 kbps |
| WAV | uncompressed |

abcde always makes a verified FLAC rip first. For other formats that FLAC is
converted with ffmpeg, then tagged with mutagen: ID3v2.3 for MP3/WAV, MP4 atoms
for AAC/ALAC, Vorbis comments for Ogg/Opus. Tags use MusicBrainz Picard's names.
ReplayGain is measured on the FLAC and copied across (Opus gets `R128_*` gains).

## How it uses abcde

The GUI writes your edited metadata as a local CDDB entry plus a one-off
`abcde.conf`, then runs `abcde -N` (non-interactive), so abcde never asks
questions. Your `~/.abcde.conf` is still read first, and the GUI's settings
override it. Work files go in `~/.cache/abcde-gui/` and are removed after a
successful rip. If a rip fails they are kept for inspection.

## Requirements

    sudo apt install abcde cdparanoia cd-discid flac python3-gi gir1.2-adw-1

    # only needed for formats other than FLAC
    sudo apt install ffmpeg python3-mutagen

(`libdiscid0` is used if present, for exact MusicBrainz IDs on enhanced CDs.)

## Run / install

    ./abcde-gui          # run from this folder
    ./install.sh         # add "CD Ripper" to your app menu (~/.local)

Settings: `~/.config/abcde-gui/settings.json`.

## Flatpak

Everything abcde needs (abcde, cdparanoia, cd-discid, libdiscid, mutagen) is
bundled. flac and ffmpeg come from the GNOME 51 runtime, so nothing has to be
installed on the host.

    # one-time: build tools (per-user, no sudo)
    flatpak install --user flathub org.gnome.Sdk//51 org.gnome.Platform//51 org.flatpak.Builder

    ./flatpak/build.sh           # build and install for this user
    ./flatpak/build.sh bundle    # also write cd-ripper.flatpak, a single file
                                 # you can copy to another machine and install with
                                 # flatpak install --user cd-ripper.flatpak

    flatpak run io.github.MooseOnTehLoose.cd-ripper
