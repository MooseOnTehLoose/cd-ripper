from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "abcde-gui"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "abcde-gui"


def _music_dir() -> str:
    try:
        from gi.repository import GLib
        d = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_MUSIC)
        if d and d != str(Path.home()):
            return d
    except (ImportError, AttributeError):
        pass
    return str(Path.home() / "Music")


PATH_PRESETS = [
    ("Artist/Album/01 - Title", "{albumartist}/{album}/{track} - {title}"),
    ("Artist/Album (Year)/01 - Title", "{albumartist}/{album} ({year})/{track} - {title}"),
    ("Artist/Year - Album/01 - Title", "{albumartist}/{year} - {album}/{track} - {title}"),
    ("Artist - Album/01 - Title", "{albumartist} - {album}/{track} - {title}"),
    ("Artist/Album/01 - Artist - Title", "{albumartist}/{album}/{track} - {artist} - {title}"),
]


@dataclass
class Settings:
    device: str = "/dev/cdrom"
    library_dir: str = ""
    path_template: str = PATH_PRESETS[0][1]
    windows_safe: bool = True
    output_format: str = "flac"            # see formats.FORMATS
    format_quality: dict = field(default_factory=dict)   # format id -> quality id
    flac_level: int = 8
    verify: bool = True
    eject: bool = True
    replaygain: bool = True
    embed_cover: bool = True
    save_cover_file: bool = True
    auto_lookup: bool = True
    max_procs: int = max(1, min(8, (os.cpu_count() or 2)))

    @classmethod
    def load(cls) -> "Settings":
        s = cls()
        try:
            data = json.loads((CONFIG_DIR / "settings.json").read_text())
            names = {f.name for f in fields(cls)}
            for k, v in data.items():
                if k in names:
                    setattr(s, k, v)
        except (OSError, ValueError):
            pass
        if not s.library_dir:
            s.library_dir = _music_dir()
        return s

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        (CONFIG_DIR / "settings.json").write_text(json.dumps(asdict(self), indent=2))
