"""Minimal MusicBrainz / Cover Art Archive client (stdlib only)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .model import Album, Track

API = "https://musicbrainz.org/ws/2/"
USER_AGENT = f"abcde-gui/{__version__} ( desktop CD ripping front-end )"
INC = "artist-credits+recordings+labels+release-groups+genres+isrcs"

_lock = threading.Lock()
_last = 0.0


class LookupError_(Exception):
    pass


def _get(path: str, params: dict) -> dict:
    """GET with MusicBrainz's 1 request/second rule and retry on 503."""
    global _last
    url = API + path + "?" + urllib.parse.urlencode({**params, "fmt": "json"})
    for attempt in range(5):
        with _lock:
            wait = 1.1 - (time.monotonic() - _last)
            if wait > 0:
                time.sleep(wait)
            _last = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            if e.code in (503, 502, 429) and attempt < 4:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise LookupError_(f"MusicBrainz returned HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise LookupError_(f"Could not reach MusicBrainz: {getattr(e, 'reason', e)}") from e
    raise LookupError_("MusicBrainz is busy, try again shortly")


def _credit(ac: list) -> tuple[str, str]:
    name = "".join(c.get("name", c["artist"]["name"]) + c.get("joinphrase", "") for c in ac or [])
    first_id = ac[0]["artist"]["id"] if ac else ""
    return name, first_id


def _best_genre(*lists) -> str:
    for gl in lists:
        if gl:
            g = max(gl, key=lambda g: g.get("count", 0))["name"]
            return " ".join(w if w.isupper() else w.capitalize() for w in g.split(" "))
    return ""


def _pick_medium(release: dict, disc_id: str, ntracks: int) -> dict | None:
    media = release.get("media") or []
    for m in media:
        if any(d.get("id") == disc_id for d in m.get("discs") or []):
            return m
    cds = [m for m in media if m.get("track-count") == ntracks]
    cds = [m for m in cds if "CD" in (m.get("format") or "CD")] or cds
    return cds[0] if cds else None


def release_to_album(release: dict, info) -> Album | None:
    medium = _pick_medium(release, info.mb_id, info.track_count)
    if medium is None:
        return None
    rg = release.get("release-group") or {}
    artist, artist_id = _credit(release.get("artist-credit"))
    li = (release.get("label-info") or [{}])[0] or {}
    album = Album(
        artist=artist,
        title=release.get("title", ""),
        date=release.get("date") or rg.get("first-release-date", ""),
        original_date=rg.get("first-release-date", ""),
        genre=_best_genre(release.get("genres"), rg.get("genres")),
        disc_number=medium.get("position", 1),
        disc_total=len(release.get("media") or [1]),
        label=(li.get("label") or {}).get("name", ""),
        catalog=li.get("catalog-number") or "",
        barcode=release.get("barcode") or "",
        mb_release_id=release["id"],
        mb_releasegroup_id=rg.get("id", ""),
        mb_albumartist_id=artist_id,
        mb_disc_id=info.mb_id,
        has_cover=bool((release.get("cover-art-archive") or {}).get("front")),
    )
    desc = [release.get("country") or "", (medium.get("format") or ""),
            release.get("disambiguation") or ""]
    album.source = "MusicBrainz: " + album.summary() + \
        "".join(f" · {d}" for d in desc if d)
    for i, t in enumerate(medium.get("tracks") or []):
        n = info.first_track + i
        rec = t.get("recording") or {}
        t_artist, t_artist_id = _credit(t.get("artist-credit") or rec.get("artist-credit"))
        isrc = info.isrcs.get(n) or ((rec.get("isrcs") or [""])[0])
        album.tracks.append(Track(
            number=n, title=t.get("title") or rec.get("title", ""),
            artist=t_artist or artist, seconds=info.track_seconds(n),
            isrc=isrc, mb_recording_id=rec.get("id", ""), mb_track_id=t.get("id", ""),
            mb_artist_id=t_artist_id))
    if not album.genre:
        album.genre = _best_genre(*[(t.get("recording") or {}).get("genres")
                                    for t in medium.get("tracks") or []])
    return album


def lookup_disc(info) -> list[Album]:
    """Exact disc-id match, falling back to fuzzy TOC matching."""
    data = _get(f"discid/{info.mb_id}", {"toc": info.mb_toc, "inc": INC, "cdstubs": "no"})
    albums = []
    for rel in data.get("releases") or []:
        a = release_to_album(rel, info)
        if a:
            albums.append(a)
    return albums


def search(info, artist: str, title: str) -> list[Album]:
    """Text search for releases with the same track count, then fetch details."""
    q = []
    if title:
        q.append(f'release:"{title}"')
    if artist:
        q.append(f'artist:"{artist}"')
    q.append(f"tracks:{info.track_count}")
    data = _get("release/", {"query": " AND ".join(q), "limit": 10})
    albums = []
    for rel in (data.get("releases") or [])[:6]:
        full = _get(f"release/{rel['id']}", {"inc": INC})
        if full:
            a = release_to_album(full, info)
            if a:
                albums.append(a)
    return albums


def fetch_cover(release_id: str) -> bytes | None:
    url = f"https://coverartarchive.org/release/{release_id}/front-1200"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for u in (url, url.replace("front-1200", "front")):
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers=req.headers),
                                        timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return None
        except (urllib.error.URLError, TimeoutError):
            return None
    return None
