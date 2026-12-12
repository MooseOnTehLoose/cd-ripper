"""Reading the CD's table of contents.

Two IDs matter:
  * the freedb/CDDB id, which abcde itself computes with cd-discid and uses to
    find the local CDDB file we hand it;
  * the MusicBrainz disc id + TOC, which we use for metadata lookup
    (computed by libdiscid when available, otherwise from cd-discid output).
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import subprocess
from dataclasses import dataclass, field


class DiscError(Exception):
    pass


@dataclass
class DiscInfo:
    device: str
    cddb_id: str                 # e.g. "a50e1d0c"
    first_track: int
    last_track: int
    offsets: list[int]           # frame offsets incl. 150 lead-in, audio tracks only
    leadout: int                 # frames, incl. lead-in
    mb_id: str = ""
    mb_toc: str = ""             # "first last leadout off1 off2 ..."
    mcn: str = ""
    isrcs: dict[int, str] = field(default_factory=dict)

    @property
    def track_count(self) -> int:
        return len(self.offsets)

    def track_seconds(self, n: int) -> float:
        """Length in seconds of track n (1-based within offsets)."""
        i = n - self.first_track
        end = self.offsets[i + 1] if i + 1 < len(self.offsets) else self.leadout
        return (end - self.offsets[i]) / 75.0

    @property
    def total_seconds(self) -> float:
        return (self.leadout - self.offsets[0]) / 75.0


def mb_disc_id(first: int, last: int, leadout: int, offsets: list[int]) -> str:
    """Compute a MusicBrainz disc id (offsets/leadout include the 150 lead-in)."""
    s = "%02X%02X%08X" % (first, last, leadout)
    table = [0] * 99
    for i, off in enumerate(offsets):
        table[i] = off
    s += "".join("%08X" % x for x in table)
    digest = hashlib.sha1(s.encode("ascii")).digest()
    return base64.b64encode(digest).decode().replace("+", ".").replace("/", "_").replace("=", "-")


def _read_libdiscid(device: str):
    path = ctypes.util.find_library("discid") or "libdiscid.so.0"
    try:
        lib = ctypes.CDLL(path)
    except OSError:
        return None
    lib.discid_new.restype = ctypes.c_void_p
    lib.discid_free.argtypes = [ctypes.c_void_p]
    lib.discid_read_sparse.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
    lib.discid_read_sparse.restype = ctypes.c_int
    for name in ("discid_get_id", "discid_get_toc_string", "discid_get_error_msg",
                 "discid_get_mcn", "discid_get_freedb_id"):
        getattr(lib, name).argtypes = [ctypes.c_void_p]
        getattr(lib, name).restype = ctypes.c_char_p
    lib.discid_get_track_isrc.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.discid_get_track_isrc.restype = ctypes.c_char_p
    for name in ("discid_get_first_track_num", "discid_get_last_track_num"):
        getattr(lib, name).argtypes = [ctypes.c_void_p]
        getattr(lib, name).restype = ctypes.c_int

    d = lib.discid_new()
    try:
        # features: 1 = read (always), 2 = MCN, 4 = ISRC
        if not lib.discid_read_sparse(d, device.encode(), 2 | 4):
            raise DiscError(lib.discid_get_error_msg(d).decode(errors="replace"))
        toc = lib.discid_get_toc_string(d).decode()
        mcn = (lib.discid_get_mcn(d) or b"").decode().strip()
        if not mcn.strip("0"):
            mcn = ""
        first = lib.discid_get_first_track_num(d)
        last = lib.discid_get_last_track_num(d)
        isrcs = {}
        for n in range(first, last + 1):
            v = (lib.discid_get_track_isrc(d, n) or b"").decode().strip()
            if v:
                isrcs[n] = v
        return lib.discid_get_id(d).decode(), toc, mcn, isrcs
    finally:
        lib.discid_free(d)


def _cd_discid(device: str, *extra: str) -> list[str]:
    try:
        out = subprocess.run(["cd-discid", *extra, device], capture_output=True,
                             text=True, timeout=60)
    except FileNotFoundError:
        raise DiscError("cd-discid is not installed")
    except subprocess.TimeoutExpired:
        raise DiscError("Timed out reading the disc")
    if out.returncode != 0:
        msg = out.stderr.strip().split(":")[-1].strip() or "could not read disc"
        raise DiscError(msg[0].upper() + msg[1:])
    return out.stdout.split()


def read_disc(device: str) -> DiscInfo:
    # What abcde will see: "discid ntracks off1 .. offN seconds"
    parts = _cd_discid(device)
    cddb_id = parts[0]
    ntracks = int(parts[1])
    offsets = [int(x) for x in parts[2:2 + ntracks]]

    # Precise leadout from the MusicBrainz-style TOC: "ntracks off1 .. offN leadout"
    mb_parts = [int(x) for x in _cd_discid(device, "--musicbrainz")]
    leadout = mb_parts[-1]
    mb_offsets = mb_parts[1:-1]
    if mb_offsets and offsets and mb_offsets[0] + 150 == offsets[0]:
        leadout += 150  # older cd-discid prints raw LBAs here

    info = DiscInfo(device=device, cddb_id=cddb_id, first_track=1,
                    last_track=len(mb_offsets) or ntracks,
                    offsets=offsets[:len(mb_offsets) or ntracks], leadout=leadout)

    lib = None
    try:
        lib = _read_libdiscid(device)
    except DiscError:
        lib = None
    if lib:
        info.mb_id, info.mb_toc, info.mcn, info.isrcs = lib
        # libdiscid handles enhanced CDs (trailing data tracks) correctly; trust its TOC
        t = [int(x) for x in info.mb_toc.split()]
        info.first_track, info.last_track, info.leadout, info.offsets = t[0], t[1], t[2], t[3:]
    else:
        info.mb_toc = " ".join(str(x) for x in
                               [info.first_track, info.last_track, info.leadout, *info.offsets])
        info.mb_id = mb_disc_id(info.first_track, info.last_track, info.leadout, info.offsets)
    return info
