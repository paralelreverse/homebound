"""Dialogs for encrypted backups: turn it on, change or enter the password, and get the files back from a drive."""

from __future__ import annotations

import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from ..crypt import MIN_PASSWORD, export, export_summary, find_backup
from ..storage import StorageError

TEXT = {
    "on": ("Encrypt Backups", "Turn On",
           "A lost or stolen backup drive then shows nothing: neither your files nor their names. Everything keeps working as "
           "before, and what is already backed up is encrypted in the background.\n\n"
           "Write the password down and keep it in a safe place, away from this PC. You need it when this PC breaks or is "
           "stolen. If the PC is gone and the password is lost, nobody can open the backup, not even the developers.\n\n"
           "In the file manager you will no longer see your files on the drive. Look at them here or on the phone."),
    "password": ("Change Password", "Change",
                 "Drives that aren't connected now get the new password when you connect them. Until then the old one opens them."),
    "unlock": ("Unlock the Backup", "Unlock",
               "The key of the encrypted backup isn't on this PC. Connect a backup drive and enter the password."),
}


def _dialog(dialog: Adw.Dialog, box: Gtk.Box) -> None:
    view = Adw.ToolbarView()
    view.add_top_bar(Adw.HeaderBar())
    scroller = Gtk.ScrolledWindow(propagate_natural_height=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=box)
    view.set_content(scroller)
    dialog.set_child(view)


def _box() -> Gtk.Box:
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin_top=12, margin_bottom=24, margin_start=24,
                   margin_end=24)


def _list(*rows) -> Gtk.ListBox:
    box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
    for r in rows:
        box.append(r)
    return box


class PasswordDialog(Adw.Dialog):
    def __init__(self, win, what: str):
        title, button, text = TEXT[what]
        super().__init__(title=title, content_width=460)
        self.win, self.vault, self.what = win, win.core.vault, what
        box = _box()
        box.append(Gtk.Label(label=text, wrap=True, xalign=0))
        self.first = Adw.PasswordEntryRow(title="Password" if what == "unlock" else f"Password (at least {MIN_PASSWORD} characters)")
        self.second = Adw.PasswordEntryRow(title="Repeat the password")
        for row in (self.first, self.second):
            row.connect("changed", self._changed)
        self.first.connect("entry-activated", lambda *_: self._go() if what == "unlock" else self.second.grab_focus())
        self.second.connect("entry-activated", lambda *_: self._go())
        box.append(_list(self.first, *([] if what == "unlock" else [self.second])))
        self.problem = Gtk.Label(wrap=True, xalign=0, css_classes=["error"], visible=False)
        box.append(self.problem)
        self.button = Gtk.Button(label=button, halign=Gtk.Align.END, css_classes=["suggested-action", "pill"], sensitive=False)
        self.button.connect("clicked", lambda *_: self._go())
        box.append(self.button)
        _dialog(self, box)
        self.first.grab_focus()

    def _changed(self, *_):
        a, b = self.first.get_text(), self.second.get_text()
        fine = bool(a) if self.what == "unlock" else len(a) >= MIN_PASSWORD and a == b
        self._say("The passwords are different." if self.what != "unlock" and len(b) >= len(a) > 0 and a != b else "")
        self.button.set_sensitive(fine)

    def _say(self, text: str) -> None:
        self.problem.set_label(text)
        self.problem.set_visible(bool(text))

    def _go(self):
        if not self.button.get_sensitive():
            return
        self.button.set_sensitive(False)
        password = self.first.get_text()
        work = {"on": self.vault.turn_on, "password": self.vault.change_password, "unlock": self.vault.unlock}[self.what]

        def thread():
            try:
                GLib.idle_add(done, work(password), None)
            except (StorageError, OSError) as e:
                GLib.idle_add(done, None, str(e))

        def done(how, error):
            if error:
                self._say(error)
                self.button.set_sensitive(True)
                return False
            self.win.toast({"on": "Backups are encrypted from now on" if how == "new" else
                            "Continuing with the encrypted backup on the drive",
                            "password": "The password was changed", "unlock": "The backup is unlocked"}[self.what])
            self.close()
            return False
        threading.Thread(target=thread, daemon=True).start()


class OpenDialog(Adw.Dialog):
    """Everything from an encrypted drive, readable, in a folder of the user's choice."""

    def __init__(self, win, human):
        super().__init__(title="Open an Encrypted Backup", content_width=500)
        self.win, self.human = win, human
        self.folder: Path | None = None
        self.dest = win.core.link.folder() / "Proto-link backup"
        self.running, self.stopping = False, False
        box = _box()
        box.append(Gtk.Label(wrap=True, xalign=0, label=(
            "Gets all files back from a backup drive, also from one of another PC. You only need the drive and its password. "
            "Nothing on the drive is changed.")))
        self.from_row = self._row("Backup drive", "Choose the drive or the backup folder on it", self._choose_from)
        self.to_row = self._row("Put the files into", str(self.dest), self._choose_to)
        self.password = Adw.PasswordEntryRow(title="Password of the backup")
        self.password.connect("changed", self._update)
        self.password.connect("entry-activated", lambda *_: self._go())
        box.append(_list(self.from_row, self.to_row, self.password))
        self.bar = Gtk.ProgressBar(visible=False, show_text=True)
        box.append(self.bar)
        self.result = Gtk.Label(wrap=True, xalign=0, selectable=True, visible=False)
        box.append(self.result)
        self.button = Gtk.Button(label="Get the Files", halign=Gtk.Align.END, css_classes=["suggested-action", "pill"])
        self.button.connect("clicked", lambda *_: self._go())
        box.append(self.button)
        _dialog(self, box)
        self.connect("closed", lambda *_: setattr(self, "stopping", True))
        self._update()

    @staticmethod
    def _row(title: str, subtitle: str, choose) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title, use_markup=False, subtitle=subtitle, subtitle_lines=2)
        button = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: choose())
        row.add_suffix(button)
        return row

    def _update(self, *_):
        self.button.set_sensitive(self.running or bool(self.folder and self.password.get_text()))
        self.button.set_label("Stop" if self.running else "Get the Files")

    def _choose(self, title: str, got) -> None:
        def chosen(dialog, result):
            try:
                folder = dialog.select_folder_finish(result)
            except GLib.Error:
                return
            if folder and folder.get_path():
                got(Path(folder.get_path()))
                self._update()
        dialog = Gtk.FileDialog(title=title, modal=True)
        if self.dest.parent.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(self.dest.parent)))
        dialog.select_folder(self.win, None, chosen)

    def _choose_from(self):
        def got(path):
            try:
                self.folder, _keys = find_backup(path)
                self.from_row.set_subtitle(str(self.folder))
                self._say("")
            except StorageError as e:
                self.folder = None
                self.from_row.set_subtitle(str(path))
                self._say(str(e), True)
        self._choose("Choose the Backup Drive", got)

    def _choose_to(self):
        def got(path):
            self.dest = path
            self.to_row.set_subtitle(str(path))
        self._choose("Choose a Folder for the Files", got)

    def _say(self, text: str, error: bool = False) -> None:
        self.result.set_css_classes(["error"] if error else [])
        self.result.set_label(text)
        self.result.set_visible(bool(text))

    def _go(self):
        if self.running:
            self.stopping = True
            return
        if not self.button.get_sensitive():
            return
        self.running, self.stopping = True, False
        self._say("")
        self.bar.set_fraction(0)
        self.bar.set_text("Looking at the drive…")
        self.bar.set_visible(True)
        self._update()
        folder, dest, password = self.folder, self.dest, self.password.get_text()

        def progress(done, total, name):
            GLib.idle_add(show, done, total, name)

        def show(done, total, name):
            self.bar.set_fraction(done / total if total else 0)
            self.bar.set_text(f"{self.human(done)} of {self.human(total)}")
            return False

        def thread():
            try:
                r = export(folder, dest, password, progress, lambda: not self.stopping)
                GLib.idle_add(done, export_summary(r), bool(r["failed"] or r["other_password"]))
            except (StorageError, OSError) as e:
                GLib.idle_add(done, str(e), True)

        def done(text, error):
            self.running = False
            self.bar.set_visible(False)
            self._say(("Stopped. Start again to go on.\n" if self.stopping else "") + text, error)
            self._update()
            return False
        threading.Thread(target=thread, daemon=True).start()
