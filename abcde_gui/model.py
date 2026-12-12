"""Album / track metadata as edited in the GUI."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field

VARIOUS = "Various Artists"


@dataclass
class Track:
    number: int
    title: str = ""
    artist: str = ""
    seconds: float = 0.0
    rip: bool = True
    isrc: str = ""
    mb_recording_id: str = ""
    mb_track_id: str = ""
    mb_artist_id: str = ""


@dataclass
class Album:
    artist: str = ""            # album artist
    title: str = ""
    date: str = ""              # YYYY or YYYY-MM-DD
    original_date: str = ""
    genre: str = ""
    disc_number: int = 1
    disc_total: int = 1
    label: str = ""
    catalog: str = ""
    barcode: str = ""
    comment: str = ""
    tracks: list[Track] = field(default_factory=list)
    # provenance
    source: str = ""            # shown in the release picker
    mb_release_id: str = ""
    mb_releasegroup_id: str = ""
    mb_albumartist_id: str = ""
    mb_disc_id: str = ""
    has_cover: bool = False

    def clone(self) -> "Album":
        return copy.deepcopy(self)

    @property
    def is_various(self) -> bool:
        """True when any ripped track has an artist differing from the album artist."""
        return any(t.artist and t.artist != self.artist for t in self.tracks)

    def summary(self) -> str:
        bits = [f"{self.artist} – {self.title}"]
        extra = [x for x in (self.date[:4], self.label, self.catalog) if x]
        if self.disc_total > 1:
            extra.append(f"disc {self.disc_number}/{self.disc_total}")
        if extra:
            bits.append(f"({', '.join(extra)})")
        return " ".join(bits)


def blank_album(info) -> Album:
    """Album with empty titles, one track per audio track on the disc."""
    a = Album(source="Blank (enter manually)", mb_disc_id=info.mb_id)
    for i, n in enumerate(range(info.first_track, info.last_track + 1)):
        a.tracks.append(Track(number=n, title=f"Track {n:02d}",
                              seconds=info.track_seconds(n),
                              isrc=info.isrcs.get(n, "")))
    return a
