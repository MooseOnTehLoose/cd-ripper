"""Write tags + cover art to non-FLAC files with mutagen.

Input is the same Vorbis-comment style list used for FLAC, e.g.
[("TITLE", "..."), ("MUSICBRAINZ_ALBUMID", "..."), ...], and is mapped to
each container's conventions (ID3 frames, MP4 atoms) using the names
MusicBrainz Picard uses, so players and Picard read them back correctly.
"""

from __future__ import annotations

import base64

# ID3 TXXX / MP4 freeform descriptions used by Picard
MB_NAMES = {
    "MUSICBRAINZ_ALBUMID": "MusicBrainz Album Id",
    "MUSICBRAINZ_RELEASEGROUPID": "MusicBrainz Release Group Id",
    "MUSICBRAINZ_ALBUMARTISTID": "MusicBrainz Album Artist Id",
    "MUSICBRAINZ_ARTISTID": "MusicBrainz Artist Id",
    "MUSICBRAINZ_RELEASETRACKID": "MusicBrainz Release Track Id",
    "MUSICBRAINZ_DISCID": "MusicBrainz Disc Id",
}
RG_KEYS = ("REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_TRACK_PEAK",
           "REPLAYGAIN_ALBUM_GAIN", "REPLAYGAIN_ALBUM_PEAK", "REPLAYGAIN_REFERENCE_LOUDNESS")


def available() -> bool:
    try:
        import mutagen  # noqa: F401
        return True
    except ImportError:
        return False


def write(path: str, fmt: str, tags: list[tuple[str, str]], rg: dict[str, str],
          cover: bytes | None, mime: str) -> None:
    t = dict(tags)
    if fmt in ("vorbis", "opus"):
        _write_ogg(path, fmt, tags, rg, cover, mime)
    elif fmt in ("mp3", "wav"):
        _write_id3(path, fmt, t, rg, cover, mime)
    elif fmt in ("aac", "alac"):
        _write_mp4(path, t, rg, cover, mime)
    else:
        raise ValueError(f"no tag writer for {fmt}")


def _db(v: str) -> float:
    return float(v.split()[0])


# ----------------------------------------------------------------- Ogg

def _write_ogg(path, fmt, tags, rg, cover, mime):
    from mutagen.flac import Picture
    if fmt == "opus":
        from mutagen.oggopus import OggOpus as Cls
    else:
        from mutagen.oggvorbis import OggVorbis as Cls
    f = Cls(path)
    f.tags.clear()
    for k, v in tags:
        f[k] = [v]
    if fmt == "opus":
        # RFC 7845: Opus uses R128_* gains (Q7.8 dB, relative to -23 LUFS)
        # instead of REPLAYGAIN_*. ReplayGain's 89 dB reference is about -18 LUFS.
        for src, dst in (("REPLAYGAIN_TRACK_GAIN", "R128_TRACK_GAIN"),
                         ("REPLAYGAIN_ALBUM_GAIN", "R128_ALBUM_GAIN")):
            if src in rg:
                f[dst] = [str(max(-32768, min(32767, round((_db(rg[src]) - 5.0) * 256))))]
    else:
        for k in RG_KEYS:
            if k in rg:
                f[k] = [rg[k]]
    if cover:
        pic = Picture()
        pic.type, pic.mime, pic.desc, pic.data = 3, mime, "", cover
        f["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]
    f.save()


# ----------------------------------------------------------------- ID3 (MP3, WAV)

def _write_id3(path, fmt, t, rg, cover, mime):
    from mutagen import id3
    if fmt == "mp3":
        from mutagen.mp3 import MP3 as Cls
    else:
        from mutagen.wave import WAVE as Cls
    f = Cls(path)
    if f.tags is None:
        f.add_tags()
    tags = f.tags
    tags.clear()

    def text(frame, key):
        if t.get(key):
            tags.add(frame(encoding=3, text=[t[key]]))

    text(id3.TIT2, "TITLE")
    text(id3.TPE1, "ARTIST")
    text(id3.TALB, "ALBUM")
    text(id3.TPE2, "ALBUMARTIST")
    text(id3.TDRC, "DATE")
    text(id3.TDOR, "ORIGINALDATE")
    text(id3.TCON, "GENRE")
    text(id3.TPUB, "LABEL")
    text(id3.TSRC, "ISRC")
    if t.get("TRACKNUMBER"):
        tot = t.get("TRACKTOTAL")
        tags.add(id3.TRCK(encoding=3, text=[t["TRACKNUMBER"] + (f"/{tot}" if tot else "")]))
    if t.get("DISCNUMBER"):
        tot = t.get("DISCTOTAL")
        tags.add(id3.TPOS(encoding=3, text=[t["DISCNUMBER"] + (f"/{tot}" if tot else "")]))
    if t.get("COMMENT"):
        tags.add(id3.COMM(encoding=3, lang="eng", desc="", text=[t["COMMENT"]]))
    if t.get("COMPILATION") == "1":
        tags.add(id3.TCMP(encoding=3, text=["1"]))
    for key in ("CATALOGNUMBER", "BARCODE"):
        if t.get(key):
            tags.add(id3.TXXX(encoding=3, desc=key, text=[t[key]]))
    for key, desc in MB_NAMES.items():
        if t.get(key):
            tags.add(id3.TXXX(encoding=3, desc=desc, text=[t[key]]))
    if t.get("MUSICBRAINZ_TRACKID"):
        tags.add(id3.UFID(owner="http://musicbrainz.org", data=t["MUSICBRAINZ_TRACKID"].encode()))
    for k in RG_KEYS:
        if k in rg:
            tags.add(id3.TXXX(encoding=3, desc=k, text=[rg[k]]))
    if cover:
        tags.add(id3.APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover))
    # ID3v2.3 is what Windows, older car stereos and many phones understand
    f.save(v2_version=3)


# ----------------------------------------------------------------- MP4 (AAC, ALAC)

def _write_mp4(path, t, rg, cover, mime):
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    tags = f.tags
    tags.clear()
    for atom, key in (("\xa9nam", "TITLE"), ("\xa9ART", "ARTIST"), ("\xa9alb", "ALBUM"),
                      ("aART", "ALBUMARTIST"), ("\xa9day", "DATE"), ("\xa9gen", "GENRE"),
                      ("\xa9cmt", "COMMENT")):
        if t.get(key):
            tags[atom] = [t[key]]

    def num(key):
        try:
            return int(t.get(key, "0"))
        except ValueError:
            return 0
    if t.get("TRACKNUMBER"):
        tags["trkn"] = [(num("TRACKNUMBER"), num("TRACKTOTAL"))]
    if t.get("DISCNUMBER"):
        tags["disk"] = [(num("DISCNUMBER"), num("DISCTOTAL"))]
    if t.get("COMPILATION") == "1":
        tags["cpil"] = True

    def free(name, value):
        tags[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(value.encode("utf-8"))]
    for key in ("ORIGINALDATE", "LABEL", "CATALOGNUMBER", "BARCODE", "ISRC"):
        if t.get(key):
            free(key, t[key])
    for key, desc in MB_NAMES.items():
        if t.get(key):
            free(desc, t[key])
    if t.get("MUSICBRAINZ_TRACKID"):
        free("MusicBrainz Track Id", t["MUSICBRAINZ_TRACKID"])
    for k in RG_KEYS:
        if k in rg:
            free(k.lower(), rg[k])
    if cover:
        fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        tags["covr"] = [MP4Cover(cover, imageformat=fmt)]
    f.save()
