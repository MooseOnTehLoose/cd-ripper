"""Output formats.

abcde always rips and encodes to FLAC (a verified, lossless copy). For any
other format the FLAC is then converted with ffmpeg and tagged with mutagen.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Quality:
    id: str
    label: str
    args: tuple[str, ...]


@dataclass(frozen=True)
class Format:
    id: str
    label: str          # shown in Preferences
    short: str          # shown on the Rip button
    ext: str
    lossless: bool
    codec: tuple[str, ...] = ()
    qualities: tuple[Quality, ...] = field(default_factory=tuple)
    default_quality: str = ""

    def quality(self, qid: str | None) -> Quality | None:
        for q in self.qualities:
            if q.id == qid:
                return q
        for q in self.qualities:
            if q.id == self.default_quality:
                return q
        return self.qualities[0] if self.qualities else None

    def ffmpeg_args(self, qid: str | None) -> list[str]:
        q = self.quality(qid)
        return [*self.codec, *(q.args if q else ())]


FORMATS: dict[str, Format] = {f.id: f for f in (
    Format("flac", "FLAC (lossless)", "FLAC", "flac", True),
    Format("alac", "ALAC / Apple Lossless (.m4a)", "ALAC", "m4a", True,
           ("-c:a", "alac", "-movflags", "+faststart")),
    Format("mp3", "MP3", "MP3", "mp3", False, ("-c:a", "libmp3lame"), (
        Quality("v0", "VBR V0, about 245 kbps (best VBR)", ("-q:a", "0")),
        Quality("v2", "VBR V2, about 190 kbps", ("-q:a", "2")),
        Quality("320", "CBR 320 kbps", ("-b:a", "320k")),
    ), "v0"),
    Format("aac", "AAC (.m4a)", "AAC", "m4a", False,
           ("-c:a", "aac", "-movflags", "+faststart"), (
        Quality("192", "192 kbps", ("-b:a", "192k")),
        Quality("256", "256 kbps", ("-b:a", "256k")),
        Quality("320", "320 kbps", ("-b:a", "320k")),
    ), "256"),
    Format("vorbis", "Ogg Vorbis", "Ogg Vorbis", "ogg", False, ("-c:a", "libvorbis"), (
        Quality("q5", "Quality 5, about 160 kbps", ("-q:a", "5")),
        Quality("q6", "Quality 6, about 192 kbps", ("-q:a", "6")),
        Quality("q8", "Quality 8, about 256 kbps", ("-q:a", "8")),
    ), "q6"),
    Format("opus", "Opus", "Opus", "opus", False, ("-c:a", "libopus", "-vbr", "on"), (
        Quality("128", "128 kbps", ("-b:a", "128k")),
        Quality("160", "160 kbps", ("-b:a", "160k")),
        Quality("192", "192 kbps", ("-b:a", "192k")),
    ), "160"),
    Format("wav", "WAV (uncompressed)", "WAV", "wav", True, ("-c:a", "pcm_s16le")),
)}


def get(fid: str) -> Format:
    return FORMATS.get(fid, FORMATS["flac"])
