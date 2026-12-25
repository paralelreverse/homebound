"""Looks through a phone's backup: folder by folder or with a search, to get back single files."""

from __future__ import annotations

import threading
import time

from gi.repository import Adw, GLib, Gtk, Pango

from .link_pages import clear, icon_button, label, open_file
from .window import action_row, human, when

PLACES = {"primary": "Internal storage", "exports": "Messages, calls, contacts and calendar", "apps": "Apps"}
ICONS = {"photos": "image-x-generic-symbolic", "videos": "video-x-generic-symbolic", "music": "audio-x-generic-symbolic"}


def place(name: str) -> str:
    return "SD card" if name.startswith("sd-") else PLACES.get(name, name)


class BackupBrowser(Adw.Dialog):
    PAGE = 200

    def __init__(self, win, device: dict):
        super().__init__(title=f"{device['name']}'s Backup", content_width=720, content_height=640)
        self.win, self.core, self.device = win, win.core, device
        self.path, self.shown, self._typing = "", 0, 0
        self.up = icon_button("go-up-symbolic", "Up", self._up)
        self.where = label("", "heading", ellipsize=Pango.EllipsizeMode.START, hexpand=True, xalign=0)
        self.deleted = Gtk.ToggleButton(label="Only Deleted", tooltip_text="Only files that are no longer on the phone")
        self.deleted.connect("toggled", lambda *_: self.show_folder())
        self.search = Gtk.SearchEntry(placeholder_text="Search in this folder", hexpand=True)
        self.search.connect("search-changed", lambda *_: self.show_folder())
        # Escape clears the search, then closes, wherever the focus is.
        keys = Gtk.ShortcutController(scope=Gtk.ShortcutScope.GLOBAL, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string("Escape"), Gtk.CallbackAction.new(self._escape)))
        self.add_controller(keys)
        bar = Gtk.Box(spacing=8, margin_top=4, margin_bottom=4, margin_start=12, margin_end=12)
        for w in (self.up, self.where):
            bar.append(w)
        bar2 = Gtk.Box(spacing=8, margin_top=4, margin_bottom=8, margin_start=12, margin_end=12)
        for w in (self.search, self.deleted):
            bar2.append(w)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"], valign=Gtk.Align.START)
        self.empty = label("", "dim-label", margin_top=24, margin_bottom=24)
        self.list.set_placeholder(self.empty)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=Adw.Clamp(
            maximum_size=860, margin_top=6, margin_bottom=18, margin_start=12, margin_end=12, child=self.list))
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        view.add_top_bar(bar)
        view.add_top_bar(bar2)
        self.toasts = Adw.ToastOverlay(child=self.scroller)
        view.set_content(self.toasts)
        self.set_child(view)
        self.set_focus(self.search)
        self.show_folder()
        # TEMPORARY PROBE
        import sys
        from gi.repository import Gdk
        print("PROBE init", __file__, __cached__, sys.version, sys.dont_write_bytecode, sys.pycache_prefix, Gtk.get_minor_version(),
              Adw.get_minor_version(), win, win.get_focus(), file=sys.stderr, flush=True)
        say = lambda *a: print("PROBE", *a, file=sys.stderr, flush=True)
        self._probes = []
        for name, w in (("win", win), ("dialog", self), ("search", self.search)):
            for phase in (Gtk.PropagationPhase.CAPTURE, Gtk.PropagationPhase.BUBBLE):
                for keep in (True, False):
                    k = Gtk.EventControllerKey(propagation_phase=phase)
                    k.connect("key-pressed", lambda _c, v, _k, _m, n=name, ph=phase.value_nick, kp=keep: say("key", Gdk.keyval_name(v), n, ph, "kept" if kp else "not kept") or False)
                    w.add_controller(k)
                    if keep:
                        self._probes.append(k)
        def state():
            say("state root", self.get_root(), "focus", win.get_focus(), "active", win.is_active(), "controllers", win.observe_controllers().get_n_items(),
                self.observe_controllers().get_n_items(), "windows", [(type(x).__name__, x.get_title(), x.is_active()) for x in Gtk.Window.list_toplevels()])
            return self.get_root() is not None
        GLib.timeout_add(1500, state)

    def toast(self, text: str, button: str = "", action=None) -> None:
        """In this dialog: the window's own messages would be behind it."""
        t = Adw.Toast(use_markup=False, title=text, timeout=4)
        if action:
            t.set_button_label(button)
            t.connect("button-clicked", lambda *_: action())
        self.toasts.add_toast(t)

    def _escape(self, *_):
        print("PROBE escape", repr(self.search.get_text()), flush=True)
        if self.search.get_text():
            self.search.set_text("")
            self.search.grab_focus()
        else:
            self.close()
        return True

    def _up(self):
        self.go(self.path.rpartition("/")[0])

    def go(self, path: str):
        self.path = path
        if self.search.get_text():
            self.search.set_text("")  # calls show_folder a moment later
        self.show_folder()
        self.search.grab_focus()  # the row that was clicked is gone

    def show_folder(self):
        clear(self.list)
        self.shown = 0
        root, _, rest = self.path.partition("/")
        self.where.set_label(" › ".join([place(root)] + (rest.split("/") if rest else [])) if root else "All files")
        self.up.set_sensitive(bool(self.path))
        self._load()
        self.scroller.get_vadjustment().set_value(0)

    def _load(self):
        search = self.search.get_text().strip()
        r = self.core.browse(self.device["id"], self.path, search, self.deleted.get_active(), offset=self.shown, limit=self.PAGE)
        self.empty.set_label("Nothing found" if search else "Nothing here was deleted from the phone" if self.deleted.get_active()
                             else "There are no files here")
        for d in r["folders"]:
            row = action_row(d["name"] if self.path else place(d["name"]),
                             f"{d['files']:,} file{'' if d['files'] == 1 else 's'} · {human(d['bytes'])}", "folder-symbolic")
            row.set_title_lines(1)
            row.set_activatable(True)
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda _r, p=d["path"]: self.go(p))
            self.list.append(row)
        for f in r["files"]:
            self.list.append(self._file(f, bool(search)))
        self.shown += len(r["files"])
        if r["more"]:
            row = action_row("Show More", "", "view-more-symbolic")
            row.set_activatable(True)
            row.connect("activated", self._more)
            self.list.append(row)

    def _more(self, row):
        self.list.remove(row)
        self._load()

    def _file(self, f: dict, searching: bool):
        folder, _, name = f["path"].rpartition("/")
        sub = f"{human(f['size'])} · {when(f['mtime'])}" + (" · deleted from the phone" if f["deleted"] else "")
        if searching:
            root, _, rest = folder.partition("/")
            sub += "\n" + " › ".join([place(root)] + (rest.split("/") if rest else []))
        row = action_row(name, sub, ICONS.get(f["category"], "text-x-generic-symbolic"))
        row.set_title_lines(1)
        row.set_activatable(True)
        row.connect("activated", lambda *_: self._save(f, name))
        if f["path"].startswith(("primary/", "sd-")) and self.device["id"] in self.core.link.connected():
            row.add_suffix(icon_button("phone-symbolic", "Put back on the phone", lambda: self._put_back(f, name)))
        row.add_suffix(icon_button("document-save-symbolic", "Save a copy in Downloads", lambda: self._save(f, name)))
        return row

    def _work(self, job, done):
        """Runs job() in the background: it reads the whole file to check it."""
        def finish(result, error):
            if error:
                self.toast(error)
            else:
                done(result)
            return False

        def work():
            try:
                GLib.idle_add(finish, job(), None)
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(finish, None, str(e) or "That didn't work.")
        threading.Thread(target=work, daemon=True).start()

    def _save(self, f: dict, name: str):
        self.toast(f"Copying {name}…")
        self._work(lambda: self.core.save_copy(self.device["id"], f["path"]),
                   lambda p: self.toast(f"Saved {p.name} in {p.parent.name}", "Open", lambda: open_file(self.win, str(p))))

    def _put_back(self, f: dict, name: str):
        def job():
            t = self.core.put_back(self.device["id"], f["path"])
            while t["state"] in ("waiting", "active"):
                if self.device["id"] not in self.core.link.connected():
                    raise RuntimeError("The phone is no longer connected.")
                time.sleep(0.2)
            if t["state"] == "failed":
                raise RuntimeError(t["error"] or "The phone couldn't save the file.")
        self.toast(f"Sending {name} to {self.device['name']}…")
        self._work(job, lambda _r: self.toast(f"{name} is back on {self.device['name']}"))
