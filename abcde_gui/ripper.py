"""Drive abcde non-interactively, then finish tagging/naming the FLAC files.

Pipeline:
  1. Write the edited metadata as a freedb-format file into a private
     CDDB directory, and an abcde.conf that points abcde at it
     (CDDBUSELOCAL=y), so abcde never asks questions or hits the network.
  2. Run `abcde -N -c job.conf <tracks>`; abcde rips with cdparanoia, encodes
     with flac and moves the results to a staging folder as NN.flac.
  3. Rewrite the Vorbis comments with metaflac (album artist, disc number,
     MusicBrainz ids, ...), embed cover art and apply ReplayGain.
  4. For other output formats, convert each FLAC with ffmpeg and write the
     same tags (plus ReplayGain and cover) with mutagen.
  5. Move each file to its final name in the music library.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from . import formats, tagging
from .model import Album
from .settings import CACHE_DIR, Settings

REQUIRED = {
    "abcde": "abcde",
    "cdparanoia": "cdparanoia",
    "cd-discid": "cd-discid",
    "flac": "flac",
    "metaflac": "flac",
}


def missing_tools(fmt: str = "flac") -> dict[str, str]:
    """Missing programs for this output format -> Debian/Ubuntu package providing them."""
    miss = {t: p for t, p in REQUIRED.items() if shutil.which(t) is None}
    if fmt != "flac":
        if shutil.which("ffmpeg") is None:
            miss["ffmpeg"] = "ffmpeg"
        if not tagging.available():
            miss["mutagen (Python)"] = "python3-mutagen"
    return miss


# ---------------------------------------------------------------- naming

_WIN_BAD = re.compile(r'[<>:"\\|?*]')


def clean_component(s: str, windows_safe: bool, is_file: bool = False) -> str:
    s = s.replace("/", "-").replace("\0", "")
    s = re.sub(r"[\x00-\x1f]", "", s)
    if windows_safe:
        s = s.replace(": ", " - ").replace(":", "-")
        s = _WIN_BAD.sub("_", s)
    s = s.strip().lstrip(".")
    s = s.rstrip() if is_file else s.rstrip(". ")
    while len(s.encode()) > 180:
        s = s[:-1]
    return s or "_"


def track_path(album: Album, track, settings: Settings) -> Path:
    multi = album.disc_total > 1
    num = f"{album.disc_number}-{track.number:02d}" if multi else f"{track.number:02d}"
    fields = {
        "albumartist": album.artist or "Unknown Artist",
        "album": album.title or "Unknown Album",
        "year": (album.date or "0000")[:4],
        "genre": album.genre or "Unknown",
        "disc": str(album.disc_number),
        "track": num,
        "title": track.title or f"Track {track.number:02d}",
        "artist": track.artist or album.artist or "Unknown Artist",
    }
    template = settings.path_template.strip().strip("/") or "{albumartist}/{album}/{track} - {title}"
    parts = []
    comps = template.split("/")
    for i, comp in enumerate(comps):
        try:
            text = comp.format(**fields)
        except (KeyError, IndexError, ValueError):
            text = comp
        parts.append(clean_component(text, settings.windows_safe, is_file=i == len(comps) - 1))
    ext = formats.get(settings.output_format).ext
    return Path(settings.library_dir).expanduser().joinpath(*parts[:-1], f"{parts[-1]}.{ext}")


# ---------------------------------------------------------------- abcde inputs

def _cddb_text(album: Album, info, all_tracks: int) -> str:
    various = album.is_various
    dartist = album.artist or "Unknown Artist"
    if various and not re.match(r"(?i)^(various|soundtrack|varios|sonora|ost)", dartist):
        various = False  # abcde -N only splits artist/title for "Various..." albums
    lines = ["# xmcd", "#", "# Track frame offsets:"]
    lines += [f"#\t{o}" for o in info.offsets]
    lines += ["#", f"# Disc length: {int(info.leadout / 75)} seconds", "#",
              "# Submitted via: abcde-gui", "#",
              f"DISCID={info.cddb_id}",
              f"DTITLE={dartist} / {album.title or 'Unknown Album'}",
              f"DYEAR={(album.date or '')[:4]}",
              f"DGENRE={album.genre}"]
    by_num = {t.number: t for t in album.tracks}
    for i in range(all_tracks):
        t = by_num.get(i + 1)
        title = (t.title if t else "") or f"Track {i + 1:02d}"
        if various:
            title = f"{(t.artist if t else '') or dartist} / {title.replace(' / ', ' - ')}"
        lines.append(f"TTITLE{i}={title}")
    lines += ["EXTD="] + [f"EXTT{i}=" for i in range(all_tracks)] + ["PLAYORDER="]
    return "\n".join(lines) + "\n"


def _conf_text(job: Path, settings: Settings) -> str:
    q = shlex.quote
    # for other formats the FLAC is only an intermediate: use a fast level
    level = int(settings.flac_level) if settings.output_format == "flac" else 1
    flacopts = f"-{level} --silent" + (" --verify" if settings.verify else "")
    v = {
        "CDROM": settings.device,
        "OUTPUTTYPE": "flac",
        "FLACOPTS": flacopts,
        "CDDBMETHOD": "cddb",
        "CDDBUSELOCAL": "y",
        "CDDBLOCALDIR": str(job / "cddb"),
        "CDDBLOCALRECURSIVE": "y",
        "CDDBCOPYLOCAL": "n",
        "OUTPUTDIR": str(job / "out"),
        "WAVOUTPUTDIR": str(job / "wav"),
        "OUTPUTFORMAT": "album/${TRACKNUM}",
        "VAOUTPUTFORMAT": "album/${TRACKNUM}",
        "ONETRACKOUTPUTFORMAT": "album/album",
        "VAONETRACKOUTPUTFORMAT": "album/album",
        "PADTRACKS": "y",
        "VARIOUSARTISTSTYLE": "forward",
        "ACTIONS": "cddb,read,encode,tag,move,clean",
        "EJECTCD": "y" if settings.eject else "n",
        "MAXPROCS": str(max(1, int(settings.max_procs))),
        "NOGAP": "n",
    }
    body = "\n".join(f"{k}={q(val)}" for k, val in v.items())
    return ("# Generated by abcde-gui for a single rip; safe to delete.\n" + body +
            "\nmungefilename () { echo \"$@\" ; }\n")


# ---------------------------------------------------------------- tagging

def vorbis_tags(album: Album, track) -> list[tuple[str, str]]:
    total = str(len(album.tracks))  # tracks on the disc, even if some are skipped
    tags = [
        ("TITLE", track.title),
        ("ARTIST", track.artist or album.artist),
        ("ALBUM", album.title),
        ("ALBUMARTIST", album.artist),
        ("DATE", album.date),
        ("ORIGINALDATE", album.original_date),
        ("GENRE", album.genre),
        ("TRACKNUMBER", str(track.number)),
        ("TRACKTOTAL", total),
        ("TOTALTRACKS", total),
        ("DISCNUMBER", str(album.disc_number)),
        ("DISCTOTAL", str(album.disc_total)),
        ("TOTALDISCS", str(album.disc_total)),
        ("LABEL", album.label),
        ("CATALOGNUMBER", album.catalog),
        ("BARCODE", album.barcode),
        ("ISRC", track.isrc),
        ("COMMENT", album.comment),
        ("COMPILATION", "1" if album.is_various else ""),
        ("MUSICBRAINZ_ALBUMID", album.mb_release_id),
        ("MUSICBRAINZ_RELEASEGROUPID", album.mb_releasegroup_id),
        ("MUSICBRAINZ_ALBUMARTISTID", album.mb_albumartist_id),
        ("MUSICBRAINZ_ARTISTID", track.mb_artist_id),
        ("MUSICBRAINZ_TRACKID", track.mb_recording_id),
        ("MUSICBRAINZ_RELEASETRACKID", track.mb_track_id),
        ("MUSICBRAINZ_DISCID", album.mb_disc_id),
    ]
    return [(k, v.strip()) for k, v in tags if v and v.strip()]


def image_mime(data: bytes) -> tuple[str, str]:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    return "", ""


# ---------------------------------------------------------------- the job

PROGRESS_RE = [
    ("read", re.compile(r"Grabbing (?:pipe )?track (\d+)")),
    ("encode", re.compile(r"Encoding track (\d+) of (\d+)")),
    ("tag", re.compile(r"Tagging track (\d+) of (\d+)")),
]


class RipJob:
    def __init__(self, album: Album, info, settings: Settings, cover: bytes | None,
                 on_log: Callable[[str], None],
                 on_progress: Callable[[float, str], None],
                 on_done: Callable[[bool, str, Path | None], None]):
        self.album = album.clone()
        self.info = info
        self.settings = settings
        self.cover = cover
        self.on_log = on_log
        self.on_progress = on_progress
        self.on_done = on_done
        self.proc: subprocess.Popen | None = None
        self.children: list[subprocess.Popen] = []
        self.cancelled = False
        self.fmt = formats.get(settings.output_format)
        self.tracks = [t for t in self.album.tracks if t.rip]
        self.job = CACHE_DIR / f"rip-{info.cddb_id}-{int(time.time())}"
        self._done = {"read": set(), "encode": set(), "tag": set()}

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def cancel(self):
        self.cancelled = True
        for p in [self.proc, *self.children]:
            if p and p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    # -- helpers
    def _progress(self, stage_text: str):
        n = max(1, len(self.tracks))
        units = len(self._done["read"]) * 0.55 + len(self._done["encode"]) * 0.3 + \
            len(self._done["tag"]) * 0.05
        self.on_progress(min(0.9, units / n * 0.9), stage_text)

    def _handle_line(self, line: str):
        line = line.rstrip()
        if not line:
            return
        self.on_log(line)
        for stage, rx in PROGRESS_RE:
            m = rx.search(line)
            if m:
                n = int(m.group(1))
                # a "Grabbing track N" line means N-1 etc. are done reading
                self._done[stage].add(n)
                label = {"read": "Reading", "encode": "Encoding", "tag": "Tagging"}[stage]
                self._progress(f"{label} track {n} ({len(self._done[stage])} of {len(self.tracks)})")

    def _metaflac(self, *args: str):
        r = subprocess.run(["metaflac", "--no-utf8-convert", *args],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"metaflac failed: {r.stderr.strip()}")

    # -- main
    def _run(self):
        ok, msg, final_dir = True, "", None
        try:
            final_dir = self._rip_and_finish()
            msg = f"Ripped {len(self.tracks)} track{'s' if len(self.tracks) != 1 else ''}"
        except Exception as e:  # noqa: BLE001 - report anything to the UI
            ok, msg = False, ("Cancelled" if self.cancelled else str(e))
        if self.job.exists() and (self.cancelled or not self._keep_job):
            shutil.rmtree(self.job, ignore_errors=True)
        self.on_done(ok, msg, final_dir)

    _keep_job = False

    def _rip_and_finish(self) -> Path:
        job = self.job
        (job / "cddb").mkdir(parents=True, exist_ok=True)
        (job / "wav").mkdir(exist_ok=True)
        (job / "out").mkdir(exist_ok=True)
        # cd-discid's track count (may include a trailing data track)
        all_tracks = max(len(self.info.offsets), max((t.number for t in self.album.tracks), default=0))
        (job / "cddb" / self.info.cddb_id).write_text(_cddb_text(self.album, self.info, all_tracks))
        conf = job / "abcde.conf"
        conf.write_text(_conf_text(job, self.settings))

        cmd = ["abcde", "-N", "-c", str(conf), *[str(t.number) for t in self.tracks]]
        self.on_log("$ " + " ".join(shlex.quote(c) for c in cmd))
        self.on_progress(0.0, "Starting abcde…")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True,
                                     cwd=job, env={**os.environ, "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8")})
        buf = b""
        while True:
            chunk = self.proc.stdout.read1(4096) if hasattr(self.proc.stdout, "read1") \
                else self.proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            *lines, buf = re.split(rb"[\r\n]", buf)
            for ln in lines:
                self._handle_line(ln.decode(errors="replace"))
        self._handle_line(buf.decode(errors="replace"))
        rc = self.proc.wait()
        if self.cancelled:
            raise RuntimeError("Cancelled")
        if rc != 0:
            self._keep_job = True
            raise RuntimeError(f"abcde exited with status {rc}; see the log for details "
                               f"(work files kept in {job})")

        staged = {int(p.stem): p for p in (job / "out" / "album").glob("*.flac") if p.stem.isdigit()}
        missing = [t.number for t in self.tracks if t.number not in staged]
        if missing:
            self._keep_job = True
            raise RuntimeError(f"abcde did not produce tracks {missing}; work files kept in {job}")

        # --- tags + cover
        self.on_progress(0.9, "Writing tags…")
        cover_file = None
        mime = ext = ""
        if self.cover:
            mime, ext = image_mime(self.cover)
            if mime:
                cover_file = job / f"cover.{ext}"
                cover_file.write_bytes(self.cover)
        known = {k for k, _ in vorbis_tags(self.album, self.tracks[0])} | {
            "TITLE", "ARTIST", "ALBUM", "DATE", "GENRE", "TRACKNUMBER", "TRACKTOTAL", "COMMENT",
            "DISCNUMBER", "ALBUMARTIST"}
        for t in self.tracks:
            f = str(staged[t.number])
            args = [f"--remove-tag={k}" for k in sorted(known)]
            args += [f"--set-tag={k}={v}" for k, v in vorbis_tags(self.album, t)]
            if cover_file and self.settings.embed_cover and self.fmt.id == "flac":
                self._metaflac("--remove", "--block-type=PICTURE", f)
                args += [f"--import-picture-from=3|{mime}|||{cover_file}"]
            self._metaflac(*args, f)
            self.on_log(f"Tagged {staged[t.number].name}: {t.title}")

        if self.settings.replaygain:
            self.on_progress(0.93, "Calculating ReplayGain…")
            self.on_log("Applying ReplayGain (track + album)")
            self._metaflac("--add-replay-gain", *[str(staged[t.number]) for t in self.tracks])

        # --- convert to another format
        if self.fmt.id != "flac":
            staged = self._convert(staged, cover_file if self.settings.embed_cover else None, mime)

        # --- move into the library
        self.on_progress(0.97, "Moving files into your library…")
        dest_dirs = set()
        for t in self.tracks:
            dest = track_path(self.album, t, self.settings)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                stem, k = dest.stem, 2
                while dest.exists():
                    dest = dest.with_name(f"{stem} ({k}){dest.suffix}")
                    k += 1
                self.on_log(f"Warning: file already existed, saved as {dest.name}")
            shutil.move(str(staged[t.number]), dest)
            dest_dirs.add(dest.parent)
            self.on_log(f"→ {dest}")
        if cover_file and self.settings.save_cover_file:
            for d in dest_dirs:
                target = d / f"cover.{ext}"
                if not target.exists():
                    shutil.copyfile(cover_file, target)
        self.on_progress(1.0, "Done")
        common = Path(os.path.commonpath([str(d) for d in dest_dirs]))
        return common

    def _read_replaygain(self, flac: Path) -> dict[str, str]:
        r = subprocess.run(["metaflac", "--no-utf8-convert", "--export-tags-to=-", str(flac)],
                           capture_output=True, text=True)
        rg = {}
        for line in r.stdout.splitlines():
            k, _, v = line.partition("=")
            if k.upper().startswith("REPLAYGAIN_"):
                rg[k.upper()] = v
        return rg

    def _convert(self, staged: dict[int, Path], cover_file: Path | None, mime: str) -> dict[int, Path]:
        fmt = self.fmt
        out_dir = self.job / "converted"
        out_dir.mkdir(exist_ok=True)
        cover = cover_file.read_bytes() if cover_file else None
        qid = self.settings.format_quality.get(fmt.id)
        q = fmt.quality(qid)
        self.on_log(f"Converting to {fmt.label}" + (f", {q.label}" if q else ""))
        args = fmt.ffmpeg_args(qid)
        done: list[int] = []
        lock = threading.Lock()

        def one(t) -> tuple[int, Path]:
            if self.cancelled:
                raise RuntimeError("Cancelled")
            src = staged[t.number]
            dst = out_dir / f"{t.number:02d}.{fmt.ext}"
            cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                   "-i", str(src), "-map", "0:a", "-map_metadata", "-1", *args, str(dst)]
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            with lock:
                self.children.append(p)
            _, err = p.communicate()
            if self.cancelled:
                raise RuntimeError("Cancelled")
            if p.returncode != 0:
                raise RuntimeError(f"ffmpeg failed on track {t.number}: "
                                   f"{err.decode(errors='replace').strip()[-400:]}")
            tagging.write(str(dst), fmt.id, vorbis_tags(self.album, t),
                          self._read_replaygain(src) if self.settings.replaygain else {},
                          cover, mime)
            with lock:
                done.append(t.number)
                n = len(done)
            self.on_log(f"Converted {dst.name}: {t.title}")
            self.on_progress(0.93 + 0.04 * n / len(self.tracks),
                             f"Converting to {fmt.short} ({n} of {len(self.tracks)})")
            return t.number, dst

        self.on_progress(0.93, f"Converting to {fmt.short}…")
        workers = max(1, min(int(self.settings.max_procs), len(self.tracks)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = dict(pool.map(one, self.tracks))
        return results
