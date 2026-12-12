from __future__ import annotations

import fcntl
import os
import re
import subprocess
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import formats  # noqa: E402
from . import musicbrainz as mb  # noqa: E402
from .disc import DiscError, read_disc  # noqa: E402
from .model import VARIOUS, Album, blank_album  # noqa: E402
from .ripper import RipJob, missing_tools, track_path  # noqa: E402
from .settings import PATH_PRESETS, Settings  # noqa: E402

CSS = b"""
.cover-frame { border-radius: 12px; background: alpha(currentColor, 0.06); }
.cover-frame picture { border-radius: 12px; }
.track-num { font-feature-settings: "tnum"; opacity: 0.6; }
.track-len { font-feature-settings: "tnum"; opacity: 0.6; }
.col-head { font-weight: bold; font-size: 0.85em; opacity: 0.6; }
.log-view { font-family: monospace; font-size: 0.85em; }
.tracks-list row { padding: 2px 6px; }
"""

# linux/cdrom.h
CDROM_DRIVE_STATUS, CDROM_DISC_STATUS = 0x5326, 0x5327
CDS_DISC_OK, CDS_AUDIO, CDS_MIXED = 4, 100, 105

SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into",
               "nor", "of", "on", "or", "the", "to", "vs", "vs.", "via", "with"}


def drive_has_audio(device: str) -> bool | None:
    """True/False if we can tell, None if the drive can't be queried."""
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if fcntl.ioctl(fd, CDROM_DRIVE_STATUS, 0x7FFFFFFF) != CDS_DISC_OK:
            return False
        return fcntl.ioctl(fd, CDROM_DISC_STATUS) in (CDS_AUDIO, CDS_MIXED)
    except OSError:
        return None
    finally:
        os.close(fd)


def title_case(s: str) -> str:
    words = s.split(" ")
    out = []
    for i, w in enumerate(words):
        core = w.strip("([\"'")
        lead = w[: len(w) - len(core)]
        prev = words[i - 1] if i else ""
        if not core:
            out.append(w)
            continue
        if any(c.isupper() for c in core[1:]) and not core.isupper():
            out.append(w)  # McCartney, iTunes
        elif core.isupper() and len(core) <= 4 and core.isalpha() and not s.isupper():
            out.append(w)  # acronyms: USA, DJ
        elif (core.lower() in SMALL_WORDS and 0 < i < len(words) - 1
              and not lead and not prev.endswith((":", "-", "–"))):
            out.append(core.lower())
        else:
            low = core.lower()
            out.append(lead + low[:1].upper() + low[1:])
    return " ".join(out)


def fmt_len(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 \
        else f"{sec // 60}:{sec % 60:02d}"


def run_bg(fn, on_ok, on_err=None):
    def worker():
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001
            if on_err:
                GLib.idle_add(on_err, e)
            return
        GLib.idle_add(on_ok, res)
    threading.Thread(target=worker, daemon=True).start()


# ====================================================================== track row

class TrackRow(Gtk.ListBoxRow):
    def __init__(self, win: "MainWindow", track, groups):
        super().__init__(activatable=False, selectable=False)
        self.win, self.track = win, track
        box = Gtk.Box(spacing=8, margin_top=2, margin_bottom=2)
        self.check = Gtk.CheckButton(active=track.rip, tooltip_text="Rip this track")
        self.check.connect("toggled", self._on_toggle)
        num = Gtk.Label(label=f"{track.number:02d}", xalign=1, width_chars=3)
        num.add_css_class("track-num")
        self.title = Gtk.Entry(text=track.title, hexpand=True, placeholder_text="Title")
        self.artist = Gtk.Entry(text=track.artist, placeholder_text="Track artist")
        self.title.connect("changed", lambda e: setattr(track, "title", e.get_text()))
        self.artist.connect("changed", self._on_artist)
        self.title.connect("activate", lambda e: win.focus_next_title(self))
        length = Gtk.Label(label=fmt_len(track.seconds), xalign=1, width_chars=6)
        length.add_css_class("track-len")
        for w, g in zip((self.check, num, self.artist, length), groups):
            g.add_widget(w)
        for w in (self.check, num, self.title, self.artist, length):
            box.append(w)
        self.set_child(box)

    def _on_toggle(self, b):
        self.track.rip = b.get_active()
        self.win.update_summary()

    def _on_artist(self, e):
        self.track.artist = e.get_text()
        self.win.update_summary()

    def refresh(self):
        self.check.set_active(self.track.rip)
        self.title.set_text(self.track.title)
        self.artist.set_text(self.track.artist)


# ====================================================================== main window

class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="CD Ripper", default_width=1180,
                         default_height=760)
        self.settings = Settings.load()
        self.info = None
        self.album: Album | None = None
        self.candidates: list[Album] = []
        self.cover: bytes | None = None
        self.cover_cache: dict[str, bytes | None] = {}
        self.rows: list[TrackRow] = []
        self.job: RipJob | None = None
        self._loading_fields = False
        self._poll_id = 0

        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        self.toasts.set_child(tv)
        self.set_content(self.toasts)

        # header
        header = Adw.HeaderBar()
        self.reload_btn = Gtk.Button(icon_name="view-refresh-symbolic",
                                     tooltip_text="Re-read disc and look up metadata")
        self.reload_btn.connect("clicked", lambda *_: self.load_disc())
        self.eject_btn = Gtk.Button(icon_name="media-eject-symbolic", tooltip_text="Eject disc")
        self.eject_btn.connect("clicked", lambda *_: self.eject())
        header.pack_start(self.reload_btn)
        header.pack_start(self.eject_btn)
        menu = Gio.Menu()
        menu.append("Preferences", "app.preferences")
        menu.append("Open Music Folder", "app.open-library")
        menu.append("About CD Ripper", "app.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Main menu"))
        tv.add_top_bar(header)

        self.banner = Adw.Banner(button_label="Copy Command")
        self.banner.connect("button-clicked", lambda b: (
            self.get_clipboard().set(self._install_cmd), self.toast("Copied. Paste it into a terminal.")))
        self._install_cmd = ""
        tv.add_top_bar(self.banner)
        self.check_tools()

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        tv.set_content(self.stack)
        self._build_empty()
        self._build_loading()
        self._build_editor()
        self._build_progress()

        self.show_empty()

    # ------------------------------------------------------------ setup helpers
    def check_tools(self):
        miss = missing_tools(self.settings.output_format)
        if miss:
            pkgs = " ".join(sorted(set(miss.values())))
            self._install_cmd = f"sudo apt install {pkgs}"
            self.banner.set_title(f"Missing programs: {', '.join(miss)}. Install with: {self._install_cmd}")
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)
        return not miss

    def toast(self, text: str, timeout=4):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=timeout))

    # ------------------------------------------------------------ pages
    def _build_empty(self):
        sp = Adw.StatusPage(icon_name="media-optical-cd-audio-symbolic",
                            title="Insert an Audio CD",
                            description="The disc will be read automatically and looked up on MusicBrainz.")
        btn = Gtk.Button(label="Read Disc", halign=Gtk.Align.CENTER)
        btn.add_css_class("pill")
        btn.add_css_class("suggested-action")
        btn.connect("clicked", lambda *_: self.load_disc())
        sp.set_child(btn)
        self.empty_page = sp
        self.stack.add_named(sp, "empty")

    def _build_loading(self):
        sp = Adw.StatusPage(title="Reading Disc…")
        spinner = Adw.Spinner(halign=Gtk.Align.CENTER, width_request=48, height_request=48)
        sp.set_paintable(None)
        sp.set_child(spinner)
        self.loading_page = sp
        self.stack.add_named(sp, "loading")

    def _build_editor(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        paned = Gtk.Box(spacing=0, vexpand=True)
        outer.append(paned)

        # ---- left: release, cover, album fields
        left_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         propagate_natural_width=True)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=18,
                       margin_bottom=18, margin_start=18, margin_end=12, width_request=360)
        left_scroll.set_child(left)
        paned.append(left_scroll)

        rel_group = Adw.PreferencesGroup(title="Release")
        self.release_model = Gtk.StringList()
        self.release_dd = Gtk.DropDown(model=self.release_model, hexpand=True,
                                       tooltip_text="Choose which release this disc is")
        self.release_dd.connect("notify::selected", self._on_release_selected)
        # make long names ellipsize in the button
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: li.set_child(
            Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)))
        f.connect("bind", lambda _f, li: li.get_child().set_label(li.get_item().get_string()))
        self.release_dd.set_factory(f)
        lf = Gtk.SignalListItemFactory()
        lf.connect("setup", lambda _f, li: li.set_child(Gtk.Label(xalign=0, wrap=True,
                                                                  max_width_chars=60)))
        lf.connect("bind", lambda _f, li: li.get_child().set_label(li.get_item().get_string()))
        self.release_dd.set_list_factory(lf)
        search_btn = Gtk.Button(icon_name="system-search-symbolic",
                                tooltip_text="Search MusicBrainz by artist and album")
        search_btn.connect("clicked", lambda *_: self.search_dialog())
        rel_box = Gtk.Box(spacing=6)
        rel_box.append(self.release_dd)
        rel_box.append(search_btn)
        rel_group.add(rel_box)
        left.append(rel_group)

        # cover
        cover_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        frame = Gtk.Box(halign=Gtk.Align.CENTER, width_request=260, height_request=260)
        frame.add_css_class("cover-frame")
        self.cover_stack = Gtk.Stack()
        self.cover_pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, width_request=260,
                                     height_request=260)
        no_cover = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER,
                           spacing=6, hexpand=True)
        no_cover.append(Gtk.Image(icon_name="image-missing-symbolic", pixel_size=48,
                                  opacity=0.4))
        no_cover.append(Gtk.Label(label="No cover art\nDrop an image here", justify=Gtk.Justification.CENTER,
                                  opacity=0.6))
        self.cover_spinner = Adw.Spinner(width_request=32, height_request=32,
                                         halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.cover_stack.add_named(self.cover_pic, "pic")
        self.cover_stack.add_named(no_cover, "none")
        self.cover_stack.add_named(self.cover_spinner, "loading")
        self.cover_stack.set_hexpand(True)
        frame.append(self.cover_stack)
        drop = Gtk.DropTarget.new(Gio.File, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_cover_drop)
        frame.add_controller(drop)
        cover_box.append(frame)
        cbtns = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        b = Gtk.Button(label="Choose Image…")
        b.connect("clicked", lambda *_: self.choose_cover())
        self.cover_remove = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove cover")
        self.cover_remove.connect("clicked", lambda *_: self.set_cover(None))
        cbtns.append(b)
        cbtns.append(self.cover_remove)
        cover_box.append(cbtns)
        left.append(cover_box)

        # album fields
        g = Adw.PreferencesGroup(title="Album")
        self.f_artist = Adw.EntryRow(title="Album Artist")
        self.f_title = Adw.EntryRow(title="Album Title")
        self.f_date = Adw.EntryRow(title="Release Date (YYYY or YYYY-MM-DD)")
        self.f_genre = Adw.EntryRow(title="Genre")
        for row in (self.f_artist, self.f_title, self.f_date, self.f_genre):
            g.add(row)
        self.f_disc = Adw.SpinRow.new_with_range(1, 99, 1)
        self.f_disc.set_title("Disc Number")
        self.f_discs = Adw.SpinRow.new_with_range(1, 99, 1)
        self.f_discs.set_title("Total Discs")
        g.add(self.f_disc)
        g.add(self.f_discs)
        left.append(g)
        g2 = Adw.PreferencesGroup(title="Details",
                                  description="Optional, saved as tags in every file")
        self.f_label = Adw.EntryRow(title="Record Label")
        self.f_catalog = Adw.EntryRow(title="Catalog Number")
        self.f_comment = Adw.EntryRow(title="Comment")
        for row in (self.f_label, self.f_catalog, self.f_comment):
            g2.add(row)
        left.append(g2)

        self._album_artist_prev = ""
        self.f_artist.connect("changed", self._on_album_artist)
        for row, attr in ((self.f_title, "title"), (self.f_date, "date"), (self.f_genre, "genre"),
                          (self.f_label, "label"), (self.f_catalog, "catalog"),
                          (self.f_comment, "comment")):
            row.connect("changed", self._on_field, attr)
        self.f_disc.connect("notify::value", self._on_disc)
        self.f_discs.connect("notify::value", self._on_disc)

        paned.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))

        # ---- right: tracks
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, spacing=8,
                        margin_top=18, margin_start=12, margin_end=18)
        tools = Gtk.Box(spacing=6)
        lbl = Gtk.Label(label="Tracks", xalign=0, hexpand=True)
        lbl.add_css_class("heading")
        tools.append(lbl)

        def tool(label, tip, cb):
            b = Gtk.Button(label=label, tooltip_text=tip)
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: cb())
            tools.append(b)

        tool("Select All", "Toggle ripping all tracks", self.toggle_all)
        tool("Title Case", "Capitalise titles, artists and album name consistently", self.do_title_case)
        tool("Album Artist → Tracks", "Set every track artist to the album artist", self.artist_to_tracks)
        tool("Split “Artist – Title”", "Split titles like “Artist - Title” or “Artist / Title” "
             "into separate artist and title", self.split_titles)
        tool("Paste Track List…", "Paste titles copied from a web page or booklet", self.paste_dialog)
        right.append(tools)

        # column headers
        self.size_groups = [Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(4)]
        head = Gtk.Box(spacing=8, margin_start=12, margin_end=12)
        heads = [Gtk.Label(label="", xalign=0), Gtk.Label(label="#", xalign=1),
                 Gtk.Label(label="Title", xalign=0, hexpand=True),
                 Gtk.Label(label="Artist", xalign=0), Gtk.Label(label="Length", xalign=1)]
        for i, h in enumerate(heads):
            h.add_css_class("col-head")
            head.append(h)
        for h, sg in zip((heads[0], heads[1], heads[3], heads[4]), self.size_groups):
            sg.add_widget(h)
        right.append(head)

        self.tracks_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.tracks_box.add_css_class("boxed-list")
        self.tracks_box.add_css_class("tracks-list")
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_bottom=18)
        inner.append(self.tracks_box)
        sw.set_child(inner)
        right.append(sw)
        paned.append(right)

        # ---- bottom bar
        bar = Gtk.ActionBar()
        self.summary = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, hexpand=True, selectable=False)
        self.dest_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, opacity=0.65)
        sbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_start=6, hexpand=True)
        sbox.append(self.summary)
        sbox.append(self.dest_label)
        bar.pack_start(sbox)
        self.rip_btn = Gtk.Button(label="Rip to FLAC")
        self.rip_btn.add_css_class("suggested-action")
        self.rip_btn.add_css_class("pill")
        self.rip_btn.connect("clicked", lambda *_: self.start_rip())
        bar.pack_end(self.rip_btn)
        outer.append(bar)
        self.stack.add_named(outer, "editor")

    def _build_progress(self):
        clamp = Adw.Clamp(maximum_size=760, margin_top=36, margin_bottom=24,
                          margin_start=24, margin_end=24)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        clamp.set_child(box)
        top = Gtk.Box(spacing=18)
        self.prog_cover = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, width_request=120,
                                      height_request=120)
        frame = Gtk.Box()
        frame.add_css_class("cover-frame")
        frame.append(self.prog_cover)
        top.append(frame)
        tb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, spacing=4)
        self.prog_title = Gtk.Label(xalign=0, wrap=True)
        self.prog_title.add_css_class("title-2")
        self.prog_sub = Gtk.Label(xalign=0, wrap=True, opacity=0.7)
        tb.append(self.prog_title)
        tb.append(self.prog_sub)
        top.append(tb)
        box.append(top)
        self.prog_bar = Gtk.ProgressBar(show_text=False, margin_top=12)
        self.prog_status = Gtk.Label(xalign=0)
        box.append(self.prog_bar)
        box.append(self.prog_status)

        self.log_buf = Gtk.TextBuffer()
        log = Gtk.TextView(buffer=self.log_buf, editable=False, cursor_visible=False,
                           monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                           top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
        log.add_css_class("log-view")
        self.log_scroll = Gtk.ScrolledWindow(min_content_height=260, vexpand=True, child=log)
        self.log_scroll.add_css_class("card")
        exp = Gtk.Expander(label="abcde output", child=self.log_scroll, vexpand=True)
        self.log_expander = exp
        box.append(exp)

        btns = Gtk.Box(spacing=10, halign=Gtk.Align.END)
        self.cancel_btn = Gtk.Button(label="Cancel")
        self.cancel_btn.add_css_class("destructive-action")
        self.cancel_btn.connect("clicked", lambda *_: self.cancel_rip())
        self.open_btn = Gtk.Button(label="Open Folder", visible=False)
        self.open_btn.connect("clicked", lambda *_: self.open_folder(self._done_dir))
        self.back_btn = Gtk.Button(label="Back to Editor", visible=False)
        self.back_btn.connect("clicked", lambda *_: self.stack.set_visible_child_name("editor"))
        self.again_btn = Gtk.Button(label="Rip Another Disc", visible=False)
        self.again_btn.add_css_class("suggested-action")
        self.again_btn.connect("clicked", lambda *_: self.show_empty())
        for b in (self.cancel_btn, self.back_btn, self.open_btn, self.again_btn):
            btns.append(b)
        box.append(btns)
        self._done_dir = None
        self.stack.add_named(clamp, "progress")

    # ------------------------------------------------------------ disc flow
    def show_empty(self):
        self.info = None
        self.album = None
        self.stack.set_visible_child_name("empty")
        self.reload_btn.set_sensitive(True)
        self.eject_btn.set_sensitive(True)
        if not self._poll_id:
            self._poll_id = GLib.timeout_add_seconds(2, self._poll_drive)

    def _poll_drive(self):
        if self.stack.get_visible_child_name() != "empty":
            self._poll_id = 0
            return False
        state = drive_has_audio(self.settings.device)
        if state:
            self._poll_id = 0
            self.load_disc()
            return False
        if state is None:
            self.empty_page.set_description(
                f"Can't access the drive at {self.settings.device}. "
                "Check the device in Preferences.")
        return True

    def load_disc(self):
        if self.job:
            return
        self.loading_page.set_title("Reading Disc…")
        self.loading_page.set_description("")
        self.stack.set_visible_child_name("loading")
        dev = self.settings.device

        def work():
            info = read_disc(dev)
            GLib.idle_add(self.loading_page.set_title, "Looking Up Metadata…")
            GLib.idle_add(self.loading_page.set_description,
                          f"{info.track_count} tracks · {fmt_len(info.total_seconds)}")
            albums, err = [], None
            if self.settings.auto_lookup:
                try:
                    albums = mb.lookup_disc(info)
                except mb.LookupError_ as e:
                    err = str(e)
            return info, albums, err

        def ok(res):
            info, albums, err = res
            self.info = info
            self.cover_cache.clear()
            blank = blank_album(info)
            self.set_candidates(albums + [blank], select=0)
            self.stack.set_visible_child_name("editor")
            if err:
                self.toast(err)
            elif self.settings.auto_lookup and not albums:
                self.toast("This disc isn't on MusicBrainz. Try searching, or type the details in.")
            elif len(albums) > 1:
                self.toast(f"{len(albums)} matching releases found. Pick the right one at the top left.")

        def fail(e):
            self.show_empty()
            if isinstance(e, DiscError):
                self.toast(f"Couldn't read the disc: {e}")
            else:
                self.toast(f"Error: {e}")

        run_bg(work, ok, fail)

    def eject(self):
        subprocess.Popen(["eject", self.settings.device], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        if not self.job:
            self.show_empty()

    # ------------------------------------------------------------ candidates / album
    def set_candidates(self, albums: list[Album], select: int):
        self.candidates = albums
        self._loading_fields = True
        self.release_model.splice(0, self.release_model.get_n_items(),
                                  [a.source for a in albums])
        self._loading_fields = False
        self.release_dd.set_selected(select)
        self.apply_album(albums[select].clone())

    def _on_release_selected(self, dd, _p):
        if self._loading_fields:
            return
        i = dd.get_selected()
        if 0 <= i < len(self.candidates):
            keep = self.album
            new = self.candidates[i].clone()
            if keep and not new.mb_release_id:
                # switching to "blank": keep the user's rip selections only
                for t_new, t_old in zip(new.tracks, keep.tracks):
                    t_new.rip = t_old.rip
            self.apply_album(new)

    def apply_album(self, album: Album):
        if self.album:  # carry over which tracks were selected for ripping
            sel = {t.number: t.rip for t in self.album.tracks}
            for t in album.tracks:
                t.rip = sel.get(t.number, True)
        self.album = album
        self._loading_fields = True
        self.f_artist.set_text(album.artist)
        self._album_artist_prev = album.artist
        self.f_title.set_text(album.title)
        self.f_date.set_text(album.date)
        self.f_genre.set_text(album.genre)
        self.f_disc.set_value(album.disc_number)
        self.f_discs.set_value(album.disc_total)
        self.f_label.set_text(album.label)
        self.f_catalog.set_text(album.catalog)
        self.f_comment.set_text(album.comment)
        self._loading_fields = False

        self.tracks_box.remove_all()
        self.rows = []
        for t in album.tracks:
            r = TrackRow(self, t, self.size_groups)
            self.rows.append(r)
            self.tracks_box.append(r)
        self.update_summary()

        if album.mb_release_id and album.has_cover:
            self.load_cover(album.mb_release_id)
        elif album.mb_release_id:
            self.set_cover(None)

    def load_cover(self, release_id: str):
        if release_id in self.cover_cache:
            self.set_cover(self.cover_cache[release_id])
            return
        self.cover_stack.set_visible_child_name("loading")

        def ok(data):
            self.cover_cache[release_id] = data
            if self.album and self.album.mb_release_id == release_id:
                self.set_cover(data)
        run_bg(lambda: mb.fetch_cover(release_id), ok, lambda e: ok(None))

    def set_cover(self, data: bytes | None):
        self.cover = data
        tex = None
        if data:
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
            except GLib.Error:
                tex = None
                self.cover = None
                self.toast("That image couldn't be loaded")
        self.cover_pic.set_paintable(tex)
        self.prog_cover.set_paintable(tex)
        self.cover_stack.set_visible_child_name("pic" if tex else "none")
        self.cover_remove.set_sensitive(tex is not None)

    def _load_cover_file(self, gfile: Gio.File):
        try:
            ok, data, _ = gfile.load_contents(None)
        except GLib.Error as e:
            self.toast(f"Couldn't open image: {e.message}")
            return
        if data[:3] != b"\xff\xd8\xff" and data[:8] != b"\x89PNG\r\n\x1a\n":
            self.toast("Please choose a JPEG or PNG image")
            return
        self.set_cover(bytes(data))

    def _on_cover_drop(self, _t, value, _x, _y):
        self._load_cover_file(value)
        return True

    def choose_cover(self):
        flt = Gtk.FileFilter(name="Images")
        flt.add_mime_type("image/jpeg")
        flt.add_mime_type("image/png")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dlg = Gtk.FileDialog(title="Choose Cover Image", filters=filters)

        def done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            self._load_cover_file(f)
        dlg.open(self, None, done)

    # ------------------------------------------------------------ field handlers
    def _on_field(self, row, attr):
        if self._loading_fields or not self.album:
            return
        setattr(self.album, attr, row.get_text())
        self.update_summary()

    def _on_disc(self, *_):
        if self._loading_fields or not self.album:
            return
        self.album.disc_number = int(self.f_disc.get_value())
        self.album.disc_total = max(int(self.f_discs.get_value()), self.album.disc_number)
        self.update_summary()

    def _on_album_artist(self, row):
        if self._loading_fields or not self.album:
            return
        new, old = row.get_text(), self._album_artist_prev
        self.album.artist = new
        # keep tracks that followed the album artist in sync
        for r in self.rows:
            if r.track.artist == old or not r.track.artist:
                r.artist.set_text(new)
        self._album_artist_prev = new
        self.update_summary()

    def focus_next_title(self, row):
        i = self.rows.index(row)
        if i + 1 < len(self.rows):
            self.rows[i + 1].title.grab_focus()

    def update_summary(self):
        if not self.album:
            return
        sel = [t for t in self.album.tracks if t.rip]
        total = sum(t.seconds for t in sel)
        self.summary.set_markup(
            f"<b>{len(sel)} of {len(self.album.tracks)} tracks</b> · {fmt_len(total)}"
            + (" · Various artists" if self.album.is_various else ""))
        if sel:
            p = track_path(self.album, sel[0], self.settings)
            home = str(Path.home())
            s = str(p)
            self.dest_label.set_text("Saves as " + ("~" + s[len(home):] if s.startswith(home) else s))
        else:
            self.dest_label.set_text("No tracks selected")
        self.rip_btn.set_label(f"Rip to {formats.get(self.settings.output_format).short}")
        self.rip_btn.set_sensitive(bool(sel) and self.job is None)

    # ------------------------------------------------------------ tag tools
    def toggle_all(self):
        on = not all(r.track.rip for r in self.rows)
        for r in self.rows:
            r.check.set_active(on)

    def do_title_case(self):
        for r in self.rows:
            r.title.set_text(title_case(r.title.get_text()))
            r.artist.set_text(title_case(r.artist.get_text()))
        self.f_title.set_text(title_case(self.f_title.get_text()))
        self.f_artist.set_text(title_case(self.f_artist.get_text()))

    def artist_to_tracks(self):
        for r in self.rows:
            r.artist.set_text(self.album.artist)

    def split_titles(self):
        n = 0
        for r in self.rows:
            m = re.match(r"^\s*(.+?)\s+(?:/|-|–|—)\s+(.+)$", r.title.get_text())
            if m:
                r.artist.set_text(m.group(1).strip())
                r.title.set_text(m.group(2).strip())
                n += 1
        if n and self.album and self.album.is_various and not self.album.artist.strip():
            self.f_artist.set_text(VARIOUS)
        self.toast(f"Split {n} track{'s' if n != 1 else ''}" if n else
                   "No titles looked like “Artist - Title”")

    def paste_dialog(self):
        dlg = Adw.AlertDialog(heading="Paste Track List",
                              body="One track per line. Leading track numbers and trailing "
                                   "times like “3:45” are removed automatically.")
        buf = Gtk.TextBuffer()
        tv = Gtk.TextView(buffer=buf, top_margin=8, bottom_margin=8, left_margin=8,
                          right_margin=8, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        sw = Gtk.ScrolledWindow(min_content_height=260, min_content_width=420, child=tv)
        sw.add_css_class("card")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(sw)
        split = Gtk.CheckButton(label="Lines are “Artist - Title”")
        box.append(split)
        dlg.set_extra_child(box)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("apply", "Apply")
        dlg.set_response_appearance("apply", Adw.ResponseAppearance.SUGGESTED)

        def resp(_d, r):
            if r != "apply":
                return
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            lines = [ln for ln in (self._clean_line(x) for x in text.splitlines()) if ln]
            for row, line in zip(self.rows, lines):
                if split.get_active() and re.search(r"\s[-–/]\s", line):
                    a, t = re.split(r"\s[-–/]\s", line, maxsplit=1)
                    row.artist.set_text(a.strip())
                    row.title.set_text(t.strip())
                else:
                    row.title.set_text(line)
            if len(lines) != len(self.rows):
                self.toast(f"Pasted {len(lines)} lines for {len(self.rows)} tracks. Check the end of the list.")
        dlg.connect("response", resp)
        dlg.present(self)
        tv.grab_focus()

    @staticmethod
    def _clean_line(s: str) -> str:
        s = s.strip().strip("\"“”")
        s = re.sub(r"^(?:[A-D]?\d{1,2}|[A-D])\s*[.):\-–]?\s+", "", s)   # 1.  01 -  A1
        s = re.sub(r"\s*[\(\[]?\d{1,2}:\d{2}(?::\d{2})?[\)\]]?\s*$", "", s)  # 3:45 / (3:45)
        return s.strip()

    def search_dialog(self):
        if not self.info:
            return
        dlg = Adw.AlertDialog(heading="Search MusicBrainz",
                              body=f"Find releases with {self.info.track_count} tracks.")
        group = Adw.PreferencesGroup()
        ea = Adw.EntryRow(title="Artist", text=self.album.artist if self.album else "")
        et = Adw.EntryRow(title="Album", text=self.album.title if self.album else "")
        group.add(ea)
        group.add(et)
        dlg.set_extra_child(group)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("search", "Search")
        dlg.set_response_appearance("search", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("search")
        et.connect("entry-activated", lambda *_: (dlg.close(), resp(dlg, "search")))

        def resp(_d, r):
            if r != "search":
                return
            artist, title = ea.get_text().strip(), et.get_text().strip()
            if not (artist or title):
                return
            self.toast("Searching MusicBrainz…", timeout=2)
            info = self.info

            def ok(albums):
                if not albums:
                    self.toast("No releases with a matching track count were found")
                    return
                known = {a.mb_release_id for a in self.candidates}
                new = [a for a in albums if a.mb_release_id not in known]
                blank = [a for a in self.candidates if not a.mb_release_id]
                rest = [a for a in self.candidates if a.mb_release_id]
                self.set_candidates(new + rest + blank, select=0)
                self.toast(f"Found {len(albums)} release{'s' if len(albums) != 1 else ''}")
            run_bg(lambda: mb.search(info, artist, title), ok,
                   lambda e: self.toast(str(e)))
        dlg.connect("response", resp)
        dlg.present(self)

    # ------------------------------------------------------------ ripping
    def start_rip(self):
        if not self.album or self.job:
            return
        if not self.check_tools():
            self.toast("Install the missing programs shown at the top first")
            return
        a = self.album
        a.artist, a.title = a.artist.strip(), a.title.strip()
        if not a.artist or not a.title:
            self.toast("Please fill in the album artist and title")
            (self.f_artist if not a.artist else self.f_title).grab_focus()
            return
        lib = Path(self.settings.library_dir).expanduser()
        try:
            lib.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.toast(f"Can't use music folder: {e}")
            return

        self.log_buf.set_text("")
        self.prog_title.set_text(a.title)
        self.prog_sub.set_text(f"{a.artist}" + (f" · {a.date[:4]}" if a.date else ""))
        self.prog_bar.set_fraction(0)
        self.prog_status.set_text("Starting…")
        self.cancel_btn.set_visible(True)
        self.cancel_btn.set_sensitive(True)
        for b in (self.open_btn, self.again_btn, self.back_btn):
            b.set_visible(False)
        self.stack.set_visible_child_name("progress")
        self.reload_btn.set_sensitive(False)
        self.eject_btn.set_sensitive(False)

        idle = GLib.idle_add
        self.job = RipJob(a, self.info, self.settings, self.cover,
                          on_log=lambda s: idle(self._log, s),
                          on_progress=lambda f, t: idle(self._progress, f, t),
                          on_done=lambda ok, m, d: idle(self._done, ok, m, d))
        self.job.start()

    def _log(self, line: str):
        self.log_buf.insert(self.log_buf.get_end_iter(), line + "\n")
        adj = self.log_scroll.get_vadjustment()
        GLib.idle_add(lambda: adj.set_value(adj.get_upper()) and False)

    def _progress(self, frac: float, text: str):
        self.prog_bar.set_fraction(frac)
        self.prog_status.set_text(text)

    def _done(self, ok: bool, msg: str, folder):
        self.job = None
        self.reload_btn.set_sensitive(True)
        self.eject_btn.set_sensitive(True)
        self.cancel_btn.set_visible(False)
        self._done_dir = folder
        if ok:
            self.prog_bar.set_fraction(1)
            self.prog_status.set_markup(f"<b>{GLib.markup_escape_text(msg)}</b> into {GLib.markup_escape_text(str(folder))}")
            self.open_btn.set_visible(True)
            self.again_btn.set_visible(True)
            self.again_btn.grab_focus()
            app = self.get_application()
            n = Gio.Notification.new("Rip complete")
            n.set_body(f"{self.album.artist} – {self.album.title}")
            app.send_notification("rip-done", n)
        else:
            self.prog_status.set_markup(f"<b>Rip failed:</b> {GLib.markup_escape_text(msg)}"
                                        if msg != "Cancelled" else "<b>Cancelled</b>")
            self.log_expander.set_expanded(msg != "Cancelled")
            self.back_btn.set_visible(True)
            self.again_btn.set_visible(True)
        self.update_summary()

    def cancel_rip(self):
        if self.job:
            self.cancel_btn.set_sensitive(False)
            self.prog_status.set_text("Cancelling…")
            self.job.cancel()

    def open_folder(self, folder):
        if folder:
            Gtk.FileLauncher.new(Gio.File.new_for_path(str(folder))).launch(self, None, None, None)

    # ------------------------------------------------------------ preferences
    def _example_path(self) -> str:
        """Where the first selected track would be saved, for the naming preview."""
        from .model import Album, Track
        album, track = self.album, None
        if album:
            track = next((t for t in album.tracks if t.rip), album.tracks[0] if album.tracks else None)
        if not album or not track:
            album = Album(artist="Artist", title="Album Title", date="2005")
            track = Track(number=1, title="Track Title", artist="Artist")
            album.tracks = [track]
        p = str(track_path(album, track, self.settings))
        home = str(Path.home())
        return "~" + p[len(home):] if p.startswith(home) else p

    def preferences(self):
        s = self.settings
        dlg = Adw.PreferencesDialog(title="Preferences")
        # use most of the window so each page fits without scrolling
        dlg.set_content_width(max(360, min(760, self.get_width() - 48)))
        dlg.set_content_height(max(360, min(720, self.get_height() - 48)))

        def switch(group, title, attr, subtitle=""):
            row = Adw.SwitchRow(title=title, subtitle=subtitle, active=getattr(s, attr))
            row.connect("notify::active", lambda r, _p: (setattr(s, attr, r.get_active()),
                                                         s.save(), refresh_example()))
            group.add(row)
            return row

        # ============================== Output page
        page = Adw.PreferencesPage(name="output", title="Output", icon_name="folder-symbolic")
        dlg.add(page)

        g = Adw.PreferencesGroup(title="Music Folder",
                                 description="Where finished rips are saved")
        page.add(g)
        folder = Adw.ActionRow(title=s.library_dir)
        folder.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
        pick = Gtk.Button(label="Change…", valign=Gtk.Align.CENTER)
        folder.add_suffix(pick)
        folder.set_activatable_widget(pick)

        def choose(*_):
            fd = Gtk.FileDialog(title="Choose Music Folder",
                                initial_folder=Gio.File.new_for_path(s.library_dir))

            def done(d, res):
                try:
                    f = d.select_folder_finish(res)
                except GLib.Error:
                    return
                s.library_dir = f.get_path()
                folder.set_title(s.library_dir)
                s.save()
                refresh_example()
            fd.select_folder(self, None, done)
        pick.connect("clicked", choose)
        g.add(folder)

        g = Adw.PreferencesGroup(
            title="File Naming",
            description="Template fields: {albumartist} {album} {year} {genre} {disc} {track} "
                        "{title} {artist}. Use / to make folders. On multi-disc sets "
                        "{track} becomes “2-05”.")
        page.add(g)
        names = [n for n, _ in PATH_PRESETS] + ["Custom"]
        combo = Adw.ComboRow(title="Pattern", model=Gtk.StringList.new(names))
        tmpl = Adw.EntryRow(title="Template", text=s.path_template)
        idx = next((i for i, (_, t) in enumerate(PATH_PRESETS) if t == s.path_template), len(PATH_PRESETS))
        combo.set_selected(idx)
        example = Adw.ActionRow(title="Example", subtitle_selectable=True)
        example.add_css_class("property")

        def refresh_example():
            example.set_subtitle(self._example_path())
            self.update_summary()

        def on_combo(*_):
            i = combo.get_selected()
            if i < len(PATH_PRESETS):
                tmpl.set_text(PATH_PRESETS[i][1])
        combo.connect("notify::selected", on_combo)

        def on_tmpl(*_):
            s.path_template = tmpl.get_text()
            i = next((i for i, (_, t) in enumerate(PATH_PRESETS) if t == s.path_template), len(PATH_PRESETS))
            if combo.get_selected() != i:
                combo.set_selected(i)
            s.save()
            refresh_example()
        tmpl.connect("changed", on_tmpl)
        g.add(combo)
        g.add(tmpl)
        g.add(example)
        switch(g, "Windows-safe file names", "windows_safe",
               "Avoid characters like : ? * that USB drives and phones reject")

        # ============================== Format page
        page = Adw.PreferencesPage(name="format", title="Format", icon_name="audio-x-generic-symbolic")
        dlg.add(page)

        g = Adw.PreferencesGroup(title="Format")
        page.add(g)
        fmt_ids = list(formats.FORMATS)
        fmt_row = Adw.ComboRow(title="Format", model=Gtk.StringList.new(
            [formats.FORMATS[i].label for i in fmt_ids]))
        fmt_row.set_selected(fmt_ids.index(s.output_format) if s.output_format in fmt_ids else 0)
        q_row = Adw.ComboRow(title="Quality")
        lvl = Adw.SpinRow.new_with_range(0, 8, 1)
        lvl.set_title("Compression Level")
        lvl.set_subtitle("Higher makes smaller files but encodes slower. Quality is identical.")
        lvl.set_value(s.flac_level)
        lvl.connect("notify::value", lambda r, _p: (setattr(s, "flac_level", int(r.get_value())), s.save()))
        updating = [False]

        def refresh_format_rows():
            f = formats.get(s.output_format)
            updating[0] = True
            q_row.set_visible(bool(f.qualities))
            if f.qualities:
                q_row.set_model(Gtk.StringList.new([q.label for q in f.qualities]))
                cur = f.quality(s.format_quality.get(f.id))
                q_row.set_selected([q.id for q in f.qualities].index(cur.id))
            updating[0] = False
            lvl.set_visible(f.id == "flac")
            g.set_description("Lossless: an exact copy of the CD" if f.lossless else
                              "Lossy: smaller files. The CD is ripped to FLAC first, "
                              "then converted with ffmpeg.")
            self.check_tools()
            refresh_example()

        def on_format(*_):
            s.output_format = fmt_ids[fmt_row.get_selected()]
            s.save()
            refresh_format_rows()

        def on_quality(*_):
            if updating[0]:
                return
            f = formats.get(s.output_format)
            i = q_row.get_selected()
            if f.qualities and 0 <= i < len(f.qualities):
                s.format_quality[f.id] = f.qualities[i].id
                s.save()
        fmt_row.connect("notify::selected", on_format)
        q_row.connect("notify::selected", on_quality)
        g.add(fmt_row)
        g.add(q_row)
        g.add(lvl)

        g2 = Adw.PreferencesGroup(title="Encoding")
        page.add(g2)
        switch(g2, "Verify rip", "verify", "Decode each FLAC while encoding to check it")
        switch(g2, "ReplayGain", "replaygain", "Add track and album loudness tags")
        procs = Adw.SpinRow.new_with_range(1, 32, 1)
        procs.set_title("Parallel Encoders")
        procs.set_subtitle("How many tracks to encode at once")
        procs.set_value(s.max_procs)
        procs.connect("notify::value", lambda r, _p: (setattr(s, "max_procs", int(r.get_value())), s.save()))
        g2.add(procs)
        refresh_format_rows()

        # ============================== Disc page
        page = Adw.PreferencesPage(name="disc", title="Disc", icon_name="media-optical-symbolic")
        dlg.add(page)

        g = Adw.PreferencesGroup(title="Drive")
        page.add(g)
        dev = Adw.EntryRow(title="CD Device", text=s.device)
        dev.connect("changed", lambda r: (setattr(s, "device", r.get_text().strip()), s.save()))
        g.add(dev)
        switch(g, "Look up discs on MusicBrainz", "auto_lookup",
               "Fill in album and track details automatically")
        switch(g, "Eject when reading finishes", "eject")

        g = Adw.PreferencesGroup(title="Cover Art")
        page.add(g)
        switch(g, "Embed cover in files", "embed_cover", "Shows in music players and on phones")
        switch(g, "Save cover image in album folder", "save_cover_file",
               "Writes cover.jpg next to the tracks")

        # reopen on the page used last time
        dlg.set_visible_page_name(getattr(self, "_prefs_page", "output"))
        dlg.connect("closed", lambda d: setattr(self, "_prefs_page", d.get_visible_page_name()))
        dlg.present(self)


# ====================================================================== application

class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id="io.github.MooseOnTehLoose.cd-ripper",
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None

    def do_activate(self):
        if not self.win:
            self.win = MainWindow(self)
            for name, cb in (("preferences", lambda *_: self.win.preferences()),
                             ("open-library", lambda *_: self.win.open_folder(
                                 Path(self.win.settings.library_dir).expanduser())),
                             ("about", lambda *_: self.about())):
                act = Gio.SimpleAction.new(name, None)
                act.connect("activate", cb)
                self.add_action(act)
            self.set_accels_for_action("app.preferences", ["<Control>comma"])
            q = Gio.SimpleAction.new("quit", None)
            q.connect("activate", lambda *_: self.quit())
            self.add_action(q)
            self.set_accels_for_action("app.quit", ["<Control>q"])
        self.win.present()

    def about(self):
        from . import __version__
        Adw.AboutDialog(application_name="CD Ripper", version=__version__,
                        application_icon="media-optical-cd-audio",
                        comments="A graphical front-end for abcde: rip CDs to FLAC, MP3, AAC, "
                                 "Ogg Vorbis, Opus and more, with MusicBrainz metadata "
                                 "and cover art.",
                        license_type=Gtk.License.GPL_2_0).present(self.win)


def main(argv=None):
    import sys
    return App().run(argv if argv is not None else sys.argv)
