"""Main window with its sidebar, and the backup pages: Phones, Storage, Videos and Activity."""

from __future__ import annotations

import io
import threading
import time
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .. import ALPHA_SHORT, APP_NAME, CATEGORIES, VERSION
from ..crypt import keys_on
from ..link import LinkError
from ..storage import StorageError
from . import background
from .encryption import OpenDialog, PasswordDialog


# ------------------------------------------------------------------ helpers

def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB", "MB") else f"{n:.1f} {unit}"
        n /= 1000
    return str(n)


def when(ts) -> str:
    if not ts:
        return "never"
    lt, now = time.localtime(ts), time.localtime()
    if lt.tm_yday == now.tm_yday and lt.tm_year == now.tm_year:
        return time.strftime("today %H:%M", lt)
    if time.time() - ts < 2 * 86400 and (now.tm_yday - lt.tm_yday) % 365 == 1:
        return time.strftime("yesterday %H:%M", lt)
    return time.strftime("%d %b %Y %H:%M", lt)


def plain(row, title: str, subtitle: str):
    """Sets texts that may contain "&".  Markup has to be off before they are set; passing everything to
    the constructor doesn't guarantee that order."""
    row.set_use_markup(False)
    row.set_title(title)
    row.set_subtitle(subtitle)
    return row


def action_row(title: str, subtitle: str = "", icon: str | None = None) -> Adw.ActionRow:
    row = plain(Adw.ActionRow(), title, subtitle)
    if icon:
        row.add_prefix(Gtk.Image.new_from_icon_name(icon))
    return row


def combo_row(title: str, subtitle: str, labels: list[str]) -> Adw.ComboRow:
    return plain(Adw.ComboRow(model=Gtk.StringList.new(labels)), title, subtitle)


def qr_texture(text: str):
    try:
        import segno
    except ImportError:
        return None
    qr = segno.make(text, error="m")
    width, _ = qr.symbol_size(scale=1, border=3)
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=max(3, 330 // width), border=3, dark="#000000", light="#ffffff")
    return Gdk.Texture.new_from_bytes(GLib.Bytes.new(buf.getvalue()))


def confirm(parent, heading: str, body: str, action_label: str, on_yes) -> None:
    dlg = Adw.AlertDialog(heading=heading, body=body)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("yes", action_label)
    dlg.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
    dlg.set_default_response("cancel")
    dlg.connect("response", lambda d, r: on_yes() if r == "yes" else None)
    dlg.present(parent)


def alert(parent, heading: str, body: str) -> None:
    dlg = Adw.AlertDialog(heading=heading, body=body)
    dlg.add_response("ok", "OK")
    dlg.present(parent)


class Section:
    """Rows of a PreferencesGroup that are rebuilt only when their identity changes."""

    def __init__(self, group: Adw.PreferencesGroup):
        self.group = group
        self.rows: list = []
        self.sig = object()

    def rebuild(self, sig, make_rows) -> bool:
        if sig == self.sig:
            return False
        for r in self.rows:
            self.group.remove(r)
        self.rows = make_rows()
        for r in self.rows:
            self.group.add(r)
        self.sig = sig
        return True


class Attention:
    """The group at the top of a page that lists what stops backups.  Hidden while all is well."""

    def __init__(self, page: Adw.PreferencesPage, core, name: str):
        self.core, self.name = core, name
        self.group = Adw.PreferencesGroup(title="Needs attention", visible=False)
        page.add(self.group)
        self.section = Section(self.group)

    def refresh(self):
        alerts = [(a["title"], a["text"]) for a in self.core.alerts.current() if a["page"] == self.name]

        def make():
            rows = [action_row(title, text, "dialog-warning-symbolic") for title, text in alerts]
            for r in rows:
                r.set_title_lines(3)
                r.set_subtitle_lines(6)
            return rows
        self.section.rebuild(alerts, make)
        self.group.set_visible(bool(alerts))


# ===================================================================== window

CSS = """
.bubble { padding: 8px 12px; border-radius: 14px; }
.bubble.sent { background: var(--accent-bg-color); color: var(--accent-fg-color); }
.picture { padding: 0; border-radius: 14px; }
"""

# (id, title, icon); None starts the next group
PAGES = (
    ("overview", "Overview", "user-home-symbolic"),
    ("messages", "Messages", "mail-unread-symbolic"),
    ("notifications", "Notifications", "preferences-system-notifications-symbolic"),
    ("files", "Files", "folder-symbolic"),
    None,
    ("phones", "Phones", "phone-symbolic"),
    ("storage", "Storage", "drive-harddisk-symbolic"),
    ("videos", "Videos", "video-x-generic-symbolic"),
    ("activity", "Activity", "document-open-recent-symbolic"))


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        from .link_pages import FilesPage, MessagesPage, NotificationsPage, OverviewPage
        super().__init__(application=app, title=APP_NAME, default_width=940, default_height=740,
                         width_request=360, height_request=300)
        self.app = app
        self.core = app.core
        self.device_id: str | None = None    # the phone the first four pages are about
        self.devices: list[dict] = []
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(self.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.toasts = Adw.ToastOverlay()
        self.stack = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        self.pages = {}
        for name, cls in (("overview", OverviewPage), ("messages", MessagesPage), ("notifications", NotificationsPage),
                          ("files", FilesPage), ("phones", PhonesPage), ("storage", StoragePage), ("videos", VideosPage),
                          ("activity", ActivityPage)):
            self.pages[name] = cls(self)
            self.stack.add_named(self.pages[name], name)
        self.link_pages = [self.pages[n] for n in ("overview", "messages", "notifications", "files")]

        # ---- sidebar
        self.phone_choice = Gtk.DropDown(margin_start=12, margin_end=12, margin_top=6, margin_bottom=6, visible=False,
                                         tooltip_text="Which phone")
        self.phone_choice.connect("notify::selected", self._on_phone_chosen)
        self.nav = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self.nav_rows = {}
        heading = {"overview": "Phone", "phones": "Backup"}
        for entry in PAGES:
            if entry is None:
                continue
            name, title, icon = entry
            box = Gtk.Box(spacing=12, margin_top=4, margin_bottom=4)
            box.append(Gtk.Image.new_from_icon_name(icon))
            box.append(Gtk.Label(label=title, xalign=0))
            row = Gtk.ListBoxRow(child=box)
            row.page, row.heading = name, heading.get(name)
            self.nav_rows[name] = row
            self.nav.append(row)

        def header(row, _before):
            row.set_header(Gtk.Label(label=row.heading, xalign=0, margin_top=12, margin_bottom=4, margin_start=12,
                                     css_classes=["caption-heading", "dim-label"]) if row.heading else None)
        self.nav.set_header_func(header)
        self.nav.connect("row-selected", self._on_page)
        # In a narrow window the page only slides in when an entry is clicked.
        self.nav.connect("row-activated", lambda *_: self.split.set_show_content(True))
        menu = Gio.Menu()
        menu.append("Pair a Phone", "app.pair")
        menu.append(f"About {APP_NAME}", "app.about")
        menu.append("Quit and Stop Receiving Backups", "app.quit")
        side_bar = Adw.HeaderBar(title_widget=Adw.WindowTitle(title=APP_NAME))
        side_bar.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                                         tooltip_text="Main menu"))
        side = Adw.ToolbarView()
        side.add_top_bar(side_bar)
        side.add_top_bar(self.phone_choice)
        side.set_content(Gtk.ScrolledWindow(child=self.nav, hscrollbar_policy=Gtk.PolicyType.NEVER))

        # ---- page
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        view.add_top_bar(Adw.Banner(title=ALPHA_SHORT, revealed=True))
        self.alert_banner = Adw.Banner(use_markup=False, button_label="Show")
        self.alert_banner.connect("button-clicked", lambda *_: self._show_alert())
        view.add_top_bar(self.alert_banner)
        self.version_banner = Adw.Banner(use_markup=False, button_label="See What's New", action_name="app.new-version")
        view.add_top_bar(self.version_banner)
        self.toasts.set_child(self.stack)
        view.set_content(self.toasts)
        self.content = Adw.NavigationPage(child=view, title=APP_NAME)
        self.split = Adw.NavigationSplitView(sidebar=Adw.NavigationPage(child=side, title=APP_NAME), content=self.content,
                                             min_sidebar_width=190, max_sidebar_width=230)
        self.set_content(self.split)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 620sp"))
        narrow.add_setter(self.split, "collapsed", True)
        narrow.add_setter(self.pages["messages"].split, "collapsed", True)
        self.add_breakpoint(narrow)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.stack.add_controller(drop)
        self.connect("close-request", self._on_close)
        self._timer = GLib.timeout_add_seconds(2, self.refresh)
        self.refresh()
        self.show_page("overview" if self.core.config.get("locations") else "storage")

    # ------------------------------------------------------------ navigation
    def show_page(self, name: str) -> None:
        self.nav.select_row(self.nav_rows[name])
        self.split.set_show_content(True)

    def _on_page(self, _list, row):
        if row:
            self.stack.set_visible_child_name(row.page)
            self.content.set_title(next(e[1] for e in PAGES if e and e[0] == row.page))
            GLib.idle_add(lambda: self.pages[row.page].refresh() and False)

    def _refresh_phones(self):
        devices = [{"id": d["id"], "name": d["name"]} for d in self.core.db.query("SELECT id, name FROM devices ORDER BY paired_at")]
        if devices != self.devices:
            self.devices = devices
            ids = [d["id"] for d in devices]
            connected = [i for i in self.core.link.connected() if i in ids]
            keep = self.device_id if self.device_id in ids else (connected or ids or [None])[0]
            self.phone_choice.set_model(Gtk.StringList.new([d["name"] for d in devices]))
            self.phone_choice.set_visible(len(devices) > 1)
            self.device_id = keep
            if keep:
                self.phone_choice.set_selected(ids.index(keep))

    def _on_phone_chosen(self, choice, _pspec):
        i = choice.get_selected()
        if i < len(self.devices) and self.devices[i]["id"] != self.device_id:
            self.device_id = self.devices[i]["id"]
            for p in self.link_pages:
                p.refresh()

    def device_name(self) -> str:
        return next((d["name"] for d in self.devices if d["id"] == self.device_id), "The phone")

    def _refresh_alerts(self):
        alerts = self.core.alerts.current()
        if alerts:
            more = f" (and {len(alerts) - 1} more)" if len(alerts) > 1 else ""
            self.alert_banner.set_title(alerts[0]["title"] + more)
        self.alert_banner.set_revealed(bool(alerts))
        if self.core.updates.unseen():
            self.version_banner.set_title(f"{APP_NAME} {self.core.updates.available()} is out")
        self.version_banner.set_revealed(self.core.updates.unseen())

    def _show_alert(self):
        alerts = self.core.alerts.current()
        if alerts:
            self.show_page(alerts[0]["page"])

    def refresh(self) -> bool:
        try:
            self._refresh_phones()
            self._refresh_alerts()
        except Exception as e:  # noqa: BLE001
            print("refresh failed:", e)
        for p in self.pages.values():
            try:
                p.refresh()
            except Exception as e:  # noqa: BLE001 - never let a refresh kill the timer
                print("refresh failed:", e)
        return True

    def toast(self, text: str, button: str = "", action=None) -> None:
        t = Adw.Toast(use_markup=False, title=text, timeout=4)
        if action:
            t.set_button_label(button)
            t.connect("button-clicked", lambda *_: action())
        self.toasts.add_toast(t)

    def on_event(self, level: str, message: str) -> None:
        self.pages["activity"].add_event(time.time(), level, message, None)

    # ------------------------------------------------------------ phone link
    def on_link(self, kind: str, device_id: str, data: dict) -> None:
        if kind == "connected" and device_id != self.device_id and self.device_id not in self.core.link.connected():
            ids = [d["id"] for d in self.devices]
            if device_id in ids:
                self.phone_choice.set_selected(ids.index(device_id))
        if device_id != self.device_id:
            return
        if kind == "sms.changed":
            self.pages["messages"].changed()
        for p in self.link_pages:
            p.refresh()

    def ask(self, type_: str, on_answer=None, on_done=None, **fields) -> None:
        """Asks the phone in the background.  on_answer(reply) after success, on_done(error or None) always."""
        device = self.device_id
        self.run(lambda: self.core.link.request(device, type_, **fields), on_answer, on_done)

    def run(self, work, on_answer=None, on_done=None, quiet: bool = False) -> None:
        """Like ask(), for anything that takes a while and may raise a LinkError.  quiet: don't show errors."""
        device = self.device_id

        def finish(reply, error):
            if error:
                if not quiet:
                    self.toast(error)
            elif on_answer and device == self.device_id:  # not when another phone was chosen meanwhile
                on_answer(reply)
            if on_done:
                on_done(error)
            return False

        def thread():
            try:
                GLib.idle_add(finish, work(), None)
            except (LinkError, OSError) as e:
                GLib.idle_add(finish, None, str(e))
        threading.Thread(target=thread, daemon=True).start()

    def send_files(self, paths, folder: str = "") -> None:
        sent = 0
        for p in paths:
            try:
                self.core.link.offer_file(self.device_id, p, folder)
                sent += 1
            except (LinkError, OSError) as e:
                self.toast(str(e))
        if sent:
            self.toast(f"Sending {sent} files…" if sent > 1 else f"Sending {paths[0].name}…")

    def choose_files(self, folder: str = "") -> None:
        from .link_pages import file_names

        def chosen(dialog, result):
            try:
                files = dialog.open_multiple_finish(result)
            except GLib.Error:
                return
            self.send_files(file_names(files), folder)
        Gtk.FileDialog(title="Send Files to the Phone", modal=True).open_multiple(self, None, chosen)

    def _on_drop(self, _target, value, _x, _y):
        if not self.device_id or self.device_id not in self.core.link.connected():
            self.toast(f"{self.device_name()} is not connected")
            return False
        self.send_files([Path(f.get_path()) for f in value.get_files() if f.get_path()])
        return True

    def send_clipboard(self) -> None:
        def got(clipboard, result):
            try:
                text = clipboard.read_text_finish(result)
            except GLib.Error:
                text = None
            if text:
                self.ask("clipboard", lambda _r: self.toast("Clipboard sent to the phone"), text=text)
            else:
                self.toast("There is no text on the clipboard")
        self.get_clipboard().read_text_async(None, got)

    def received(self, t: dict) -> None:
        from .link_pages import open_file
        if t.get("path"):
            self.toast(f"Saved {Path(t['path']).name}", "Open", lambda: open_file(self, t["path"]))

    def open_pairing(self) -> None:
        if not self.core.config.get("locations"):
            self.toast("Tip: add a backup drive on the Storage page before the first backup")
        PairingDialog(self).present(self)

    def open_backup(self, device_id: str | None = None) -> None:
        """The files in a phone's backup.  Without an id: of the chosen phone."""
        from .browse import BackupBrowser
        device = next((d for d in self.core.list_devices() if d["id"] == (device_id or self.device_id)), None)
        if device:
            BackupBrowser(self, device).present(self)

    def _on_close(self, *_):
        GLib.source_remove(self._timer)
        stays = self.core.config.get("run_in_background", True) and self.core.config.get("alpha_accepted")
        if stays and not getattr(self.app, "_told_background", False):
            self.app._told_background = True
            n = Gio.Notification.new(APP_NAME)
            n.set_body("Still running in the background - your phone will back up when it comes home.")
            self.app.send_notification("background", n)
        self.app.window_closed()
        return False


# ================================================================= pairing

class PairingDialog(Adw.Dialog):
    def __init__(self, win: MainWindow):
        super().__init__(title="Pair a Phone", content_width=460)
        self.win = win
        self.core = win.core
        self.known = {d["id"]: d["paired_at"] for d in self.core.list_devices()}
        self.open = True

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                      margin_top=12, margin_bottom=24, margin_start=24, margin_end=24)
        steps = Gtk.Label(wrap=True, xalign=0, label=(
            "1. Install Proto-link on your Android phone\n"
            "2. Connect the phone to the same Wi-Fi network as this PC\n"
            "3. Open the app and tap “Scan QR code”"))
        box.append(steps)
        self.restore_check = Gtk.CheckButton(
            label="This is a new phone that should restore another phone's backup")
        self.restore_check.connect("toggled", lambda *_: self._new_code())
        box.append(self.restore_check)
        self.picture = Gtk.Picture(can_shrink=False, halign=Gtk.Align.CENTER)
        box.append(self.picture)
        self.expiry = Gtk.Label(css_classes=["dim-label"])
        box.append(self.expiry)
        self.warning = Gtk.Label(wrap=True, css_classes=["warning"], visible=False)
        box.append(self.warning)

        exp = Gtk.Expander(label="Can't scan? Paste this pairing code into the app instead")
        code_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6)
        self.code = Gtk.Label(selectable=True, wrap=True, xalign=0, css_classes=["monospace", "caption"])
        self.code.set_wrap_mode(Pango.WrapMode.CHAR)
        copy = Gtk.Button(label="Copy code", halign=Gtk.Align.START)
        copy.connect("clicked", self._copy)
        code_box.append(self.code)
        code_box.append(copy)
        exp.set_child(code_box)
        box.append(exp)

        fp = self.core.fingerprint
        box.append(Gtk.Label(wrap=True, xalign=0, css_classes=["dim-label", "caption"],
                             label="PC fingerprint: " + " ".join(fp[i:i + 4] for i in range(0, 32, 4)) + "…"))

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        scroller = Gtk.ScrolledWindow(propagate_natural_height=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_child(box)
        view.set_content(scroller)
        self.set_child(view)
        self.connect("closed", self._closed)
        self._new_code()
        GLib.timeout_add_seconds(1, self._tick)

    def _new_code(self):
        self.info = self.core.create_pairing(restore=self.restore_check.get_active())
        tex = qr_texture(self.info["uri"])
        if tex:
            self.picture.set_paintable(tex)
            self.picture.set_size_request(tex.get_width(), tex.get_height())
        self.code.set_label(self.info["uri"])
        if not self.info["addresses"]:
            self.warning.set_label("This PC doesn't seem to be connected to a network.")
            self.warning.set_visible(True)
        elif not self.core.server_state.get("running"):
            self.warning.set_label(self.core.server_state.get("error") or "The backup server is not running.")
            self.warning.set_visible(True)

    def _copy(self, *_):
        provider = Gdk.ContentProvider.new_for_bytes("text/plain;charset=utf-8",
                                                     GLib.Bytes.new(self.info["uri"].encode()))
        self.get_clipboard().set_content(provider)
        self.win.toast("Pairing code copied")

    def _tick(self) -> bool:
        if not self.open:
            return False
        new = [d for d in self.core.list_devices() if self.known.get(d["id"]) != d["paired_at"]]
        if new:
            again = new[0]["id"] in self.known or new[0]["files"]
            self.win.toast(f"Paired with {new[0]['name']}" + (" again. Its backup continues." if again else ""))
            self.close()
            return False
        left = int(self.info["expires"] - time.time())
        if left <= 0:
            self._new_code()
            left = int(self.info["expires"] - time.time())
        self.expiry.set_label(f"This code is valid for {left // 60}:{left % 60:02d} more minutes")
        return True

    def _closed(self, *_):
        self.open = False


# ================================================================== phones

class PhonesPage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow):
        super().__init__()
        self.win, self.core = win, win.core
        self.attention = Attention(self, self.core, "phones")
        self.group = Adw.PreferencesGroup(
            title="Paired phones",
            description="Phones back up automatically whenever they join the same Wi-Fi network as this PC. "
                        "Only new and changed files are sent, over an encrypted connection.")
        pair = Gtk.Button(label="Pair Phone", valign=Gtk.Align.CENTER, css_classes=["suggested-action"])
        pair.connect("clicked", lambda *_: win.open_pairing())
        self.group.set_header_suffix(pair)
        self.add(self.group)
        self.section = Section(self.group)
        self.rows: dict[str, Adw.ActionRow] = {}

        pc = Adw.PreferencesGroup(title="This PC")
        self.server_row = action_row("Backup server", "", "network-server-symbolic")
        pc.add(self.server_row)
        self.bg_row = Adw.SwitchRow(title="Run in the background",
                                    subtitle="Keep receiving backups when the window is closed, and start at login")
        self.bg_row.set_active(bool(self.core.config.get("run_in_background", True)))
        self.bg_row.connect("notify::active", self._on_background)
        pc.add(self.bg_row)
        warn = Adw.SpinRow.new_with_range(0, 90, 1)
        warn.set_title("Warn after days without a backup")
        warn.set_subtitle("Also when the mirror drive isn't connected that long. 0 = never")
        warn.set_value(self.core.alerts.days())
        warn.connect("notify::value", lambda r, _p: self.core.config.update(
            lambda d: d.__setitem__("warn_after_days", int(r.get_value()))))
        pc.add(warn)
        self.version_row = Adw.SwitchRow(title="Tell me about new versions")
        self.version_row.set_active(self.core.updates.enabled())
        self.version_row.connect("notify::active", lambda r, _p: self.core.config.update(
            lambda d: d.__setitem__("check_updates", r.get_active())))
        self.get_it = Gtk.Button(label="Download", valign=Gtk.Align.CENTER, action_name="app.new-version")
        self.version_row.add_suffix(self.get_it)
        pc.add(self.version_row)
        pc.add(action_row("Firewall", f"If phones can't find this PC, allow TCP port {self.core.config.get('port')} "
                                      f"and UDP port {self.core.config.get('discovery_port')} "
                                      "(e.g. “sudo ufw allow 47800/tcp && sudo ufw allow 47801/udp”).",
                          "security-medium-symbolic"))
        self.add(pc)

    def _on_background(self, row, _pspec):
        enabled = row.get_active()
        self.core.config.update(lambda d: d.__setitem__("run_in_background", enabled))
        background.set_autostart(enabled)

    def refresh(self):
        self.attention.refresh()
        devices = self.core.list_devices()

        def make():
            self.rows = {}
            if not devices:
                return [action_row("No phones paired yet", "Click “Pair Phone” and scan the QR code with the app.",
                                   "phone-symbolic")]
            out = []
            for d in devices:
                row = action_row(d["name"], "", "phone-symbolic")
                row.set_subtitle_lines(3)
                btn = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                                 tooltip_text="Unpair", css_classes=["flat"])
                btn.connect("clicked", self._unpair, d)
                restore = Gtk.Switch(active=bool(d.get("restore_access")), valign=Gtk.Align.CENTER,
                                     tooltip_text="May restore other phones' backups (e.g. a replacement phone)")
                restore.connect("state-set", self._on_restore_access, d["id"])
                look = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                                  tooltip_text="Look through the backup and get back single files")
                look.connect("clicked", lambda _b, i=d["id"]: self.win.open_backup(i))
                row.add_suffix(look)
                row.add_suffix(Gtk.Label(label="Restore others", css_classes=["dim-label", "caption"]))
                row.add_suffix(restore)
                row.add_suffix(btn)
                self.rows[d["id"]] = row
                out.append(row)
            return out

        new = self.core.updates.available()
        self.version_row.set_subtitle(f"{APP_NAME} {new} is out. This is {VERSION}." if new else
                                      f"Asks GitHub once a day. Nothing about you is sent. This is {VERSION}.")
        self.get_it.set_visible(bool(new))

        self.section.rebuild(tuple((d["id"], d["name"], d.get("restore_access"), d["recognisable"]) for d in devices), make)
        for d in devices:
            row = self.rows.get(d["id"])
            if not row:
                continue
            if d["active"] and d["session"]:
                s = d["session"]
                cur = s["current"].rsplit("/", 1)[-1]
                sub = f"Backing up now… {s['files']} files received ({human(s['bytes'])})" + (f" · {cur}" if cur else "")
            else:
                sub = f"Last backup: {when(d['last_backup_finished'])}"
                if d.get("last_backup_status") and d["last_backup_status"] != "ok":
                    sub += f" ({d['last_backup_status']})"
            sub += f"\n{d['files']:,} files · {human(d['bytes'])} on this PC"
            if d["saved_on_phone"]:
                sub += f" · {human(d['saved_on_phone'])} freed on the phone"
            if d["model"]:
                sub += f"\n{d['model']} · {d['os'] or ''} · last seen {when(d['last_seen'])} ({d['last_ip'] or '?'})"
            row.set_subtitle(sub)

        st = self.core.server_state
        if st.get("running"):
            from ..core import local_ipv4_addresses
            ips = ", ".join(local_ipv4_addresses()) or "no network"
            self.server_row.set_subtitle(f"Ready - listening on {ips} port {st['port']}")
        else:
            self.server_row.set_subtitle(st.get("error") or "Not running")

    def _on_restore_access(self, _switch, state, device_id):
        self.core.set_restore_access(device_id, state)
        return False

    def _unpair(self, _btn, d):
        confirm(self.win, f"Unpair {d['name']}?",
                "The phone will stop backing up to this PC. Files that were already backed up stay on your drives."
                + (" If you pair this phone again, its backup continues." if d["recognisable"] else ""),
                "Unpair", lambda: (self.core.remove_device(d["id"]), self.refresh()))


# ================================================================= storage

class StoragePage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow):
        super().__init__()
        self.win, self.core = win, win.core
        self._updating = False
        self._ids: list[str] = []
        self.attention = Attention(self, self.core, "storage")
        self.loc_group = Adw.PreferencesGroup(
            title="Backup drives",
            description="Folders on your hard drives where backups are stored. Add as many as you like: "
                        "when a drive is full or unplugged, the next one is used.")
        add = Gtk.Button(label="Add Drive or Folder", valign=Gtk.Align.CENTER)
        add.connect("clicked", self._add)
        self.loc_group.set_header_suffix(add)
        self.add(self.loc_group)
        self.loc_section = Section(self.loc_group)
        self.loc_rows: dict[str, tuple] = {}

        self.cat_group = Adw.PreferencesGroup(
            title="What goes where",
            description="Pick a drive for each kind of data. “Automatic” uses the first drive with enough space.")
        self.cat_rows: dict[str, Adw.ComboRow] = {}
        for key, (label, _folder) in CATEGORIES.items():
            row = combo_row(label, "", ["Automatic"])
            row.connect("notify::selected", self._on_category, key)
            self.cat_rows[key] = row
            self.cat_group.add(row)
        self.add(self.cat_group)

        secret = Adw.PreferencesGroup(title="Encryption")
        self.enc_row = action_row("Encrypt backups", "", "changes-prevent-symbolic")
        self.enc_row.set_subtitle_lines(3)
        self.enc_off = Gtk.Button(label="Turn Off", valign=Gtk.Align.CENTER, css_classes=["flat"])
        self.enc_off.connect("clicked", lambda *_: confirm(
            self.win, "Turn off encryption?", "Everything on the backup drives will be readable for whoever has them. The files "
            "are decrypted in the background; keep the drives connected.", "Turn Off",
            lambda: (self.core.vault.turn_off(), self.refresh())))
        self.enc_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self.enc_btn.connect("clicked", lambda *_: PasswordDialog(self.win, self._enc_what).present(self.win))
        self.enc_row.add_suffix(self.enc_off)
        self.enc_row.add_suffix(self.enc_btn)
        secret.add(self.enc_row)
        row = action_row("Open an encrypted backup", "Get the files back from a backup drive of this or another PC",
                         "folder-open-symbolic")
        button = Gtk.Button(label="Open…", valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: OpenDialog(self.win, human).present(self.win))
        row.add_suffix(button)
        secret.add(row)
        self.add(secret)

        safety = Adw.PreferencesGroup(title="Extra safety")
        self.mirror_row = combo_row("Mirror everything to", "Keep a second copy of every backed-up file on another drive",
                                    ["Off"])
        self.mirror_row.connect("notify::selected", self._on_mirror)
        safety.add(self.mirror_row)
        self.free_row = Adw.SpinRow.new_with_range(0, 5000, 1)
        self.free_row.set_title("Keep free on each drive (GB)")
        self.free_row.set_subtitle("Proto-link never fills a drive beyond this")
        self.free_row.set_value(float(self.core.config.get("min_free_gb", 5)))
        self.free_row.connect("notify::value", self._on_free)
        safety.add(self.free_row)
        self.versions_row = Adw.SwitchRow(
            title="Keep old versions",
            subtitle="When a file changes on the phone, the previous backup is moved to a “.versions” folder")
        self.versions_row.set_active(bool(self.core.config.get("keep_versions", True)))
        self.versions_row.connect("notify::active", lambda r, _p: self.core.config.update(
            lambda d: d.__setitem__("keep_versions", r.get_active())))
        safety.add(self.versions_row)
        self.check_row = action_row("Backup check", "", "security-high-symbolic")
        self.check_row.set_subtitle_lines(3)
        self.check_btn = Gtk.Button(label="Check Now", valign=Gtk.Align.CENTER,
                                    tooltip_text="Read every backed-up file and compare its checksum")
        self.check_btn.connect("clicked", lambda *_: (self.core.checker.check_now(), self.refresh()))
        self.check_row.add_suffix(self.check_btn)
        safety.add(self.check_row)
        self.add(safety)

    # -------------------------------------------------------------- refresh
    def refresh(self):
        self.attention.refresh()
        self.check_row.set_subtitle(self.core.checker.summary())
        self.check_btn.set_sensitive(not self.core.checker.status()["forced"])
        enc = self.core.vault.status()
        self._enc_what = "unlock" if enc["locked"] else "password" if enc["on"] else "on"
        self.enc_row.set_subtitle(enc["summary"])
        self.enc_btn.set_label({"unlock": "Enter Password…", "password": "Change Password…", "on": "Turn On…"}[self._enc_what])
        self.enc_btn.set_sensitive(enc["available"])
        self.enc_off.set_visible(enc["on"])
        statuses = self.core.storage.all_status()
        sig = tuple((s["id"], s["label"], s["path"]) for s in statuses)

        def make():
            self.loc_rows = {}
            if not statuses:
                return [action_row("No backup drive yet", "Click “Add Drive or Folder” and choose a folder on "
                                                          "the drive that should hold your phone backups.",
                                   "drive-harddisk-symbolic")]
            rows = []
            for s in statuses:
                row = action_row(s["label"], "", "drive-harddisk-symbolic")
                row.set_subtitle_lines(2)
                bar = Gtk.LevelBar(min_value=0, max_value=1, valign=Gtk.Align.CENTER, width_request=110)
                row.add_suffix(bar)
                btn = Gtk.Button(icon_name="list-remove-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                                 tooltip_text="Remove this location")
                btn.connect("clicked", self._remove, s["id"], s["label"])
                row.add_suffix(btn)
                self.loc_rows[s["id"]] = (row, bar)
                rows.append(row)
            return rows

        if self.loc_section.rebuild(sig, make):
            self._rebuild_choices(statuses)
        for s in statuses:
            row, bar = self.loc_rows.get(s["id"], (None, None))
            if not row:
                continue
            if s["online"]:
                used = 1 - s["free"] / s["total"] if s["total"] else 0
                bar.set_value(used)
                bar.set_visible(True)
                row.set_subtitle(f"{s['path']}\n{human(s['free'])} free of {human(s['total'])}")
            else:
                bar.set_visible(False)
                row.set_subtitle(f"{s['path']}\nOffline: {s['reason']}")

    def _rebuild_choices(self, statuses):
        self._updating = True
        try:
            ids = [s["id"] for s in statuses]
            labels = [s["label"] for s in statuses]
            assign = self.core.config.get("category_locations", {})
            for key, row in self.cat_rows.items():
                row.set_model(Gtk.StringList.new(["Automatic"] + labels))
                cur = assign.get(key, "auto")
                row.set_selected(ids.index(cur) + 1 if cur in ids else 0)
            self.mirror_row.set_model(Gtk.StringList.new(["Off"] + labels))
            m = self.core.config.get("mirror_location")
            self.mirror_row.set_selected(ids.index(m) + 1 if m in ids else 0)
            self._ids = ids
        finally:
            self._updating = False

    # ------------------------------------------------------------- actions
    def _on_category(self, row, _pspec, key):
        if self._updating:
            return
        i = row.get_selected()
        value = "auto" if i == 0 or i > len(self._ids) else self._ids[i - 1]

        def fn(d):
            if value == "auto":
                d["category_locations"].pop(key, None)
            else:
                d["category_locations"][key] = value
        self.core.config.update(fn)

    def _on_mirror(self, row, _pspec):
        if self._updating:
            return
        i = row.get_selected()
        value = None if i == 0 or i > len(self._ids) else self._ids[i - 1]
        self.core.config.update(lambda d: d.__setitem__("mirror_location", value))
        if value:
            self.core.mirror.wake.set()
            self.win.toast("Copying existing backups to the mirror drive in the background")

    def _on_free(self, row, _pspec):
        self.core.config.update(lambda d: d.__setitem__("min_free_gb", int(row.get_value())))

    def _add(self, *_):
        dialog = Gtk.FileDialog(title="Choose a Folder on Your Backup Drive", modal=True)
        dialog.select_folder(self.win, None, self._on_folder)

    def _on_folder(self, dialog, result):
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        path = folder.get_path() if folder else None
        if not path:
            alert(self.win, "Can't use this folder", "Please choose a folder on a local or mounted drive.")
            return
        try:
            loc = self.core.storage.add_location(path)
        except StorageError as e:
            alert(self.win, "Can't use this folder", str(e))
            return
        if keys_on(Path(loc["path"])) and not self.core.vault.on:
            alert(self.win, "This drive has an encrypted backup", "New files would be stored next to it without encryption. "
                  "To go on with the encrypted backup, turn on encryption with the same password. To get its files back, use "
                  "“Open an encrypted backup”.")
        self.win.toast(f"Backups can now be stored on {loc['label']}")
        self.refresh()

    def _remove(self, _btn, loc_id, label):
        confirm(self.win, f"Remove {label}?",
                "New backups will no longer be stored here. Files already on this drive are NOT deleted, and the "
                "index of what was backed up is kept.", "Remove",
                lambda: (self.core.storage.remove_location(loc_id), self.refresh()))


# ================================================================== videos

ENCODERS = [("auto", "Automatic (best GPU)"), ("vaapi", "VA-API (AMD / Intel GPU)"),
            ("nvenc", "NVENC (NVIDIA GPU)"), ("cpu", "CPU only (slow)")]
CODECS = [("hevc", "HEVC / H.265 (smallest)"), ("h264", "H.264 (most compatible)")]
SIZES = [(720, "720p"), (1080, "1080p"), (1440, "1440p")]
QUALITIES = [("high", "High"), ("balanced", "Balanced"), ("small", "Smallest files")]
STATE_TEXT = {"queued": "Waiting", "running": "Converting", "done": "Ready - phone will pick it up when it "
              "comes home", "failed": "Failed"}


class VideosPage(Adw.PreferencesPage):
    def __init__(self, win: MainWindow):
        super().__init__()
        self.win, self.core = win, win.core
        tc = self.core.config.transcode()
        g = Adw.PreferencesGroup(
            title="Small copies for the phone",
            description="Large videos (like 4K) stay in full quality on your drives. Your GPU makes a smaller copy, "
                        "which replaces the original on the phone once the original is safely backed up.")
        self.enabled = Adw.SwitchRow(title="Make phone-sized copies of large videos")
        self.enabled.set_active(bool(tc.get("enabled", True)))
        self.enabled.connect("notify::active", lambda r, _p: self._set("enabled", r.get_active()))
        g.add(self.enabled)
        self._choice(g, "Size on the phone", "Videos bigger than this are converted", "target_height", SIZES,
                     tc.get("target_height", 1080))
        self._choice(g, "Encoder", "", "encoder", ENCODERS, tc.get("encoder", "auto"))
        self._choice(g, "Format", "", "codec", CODECS, tc.get("codec", "hevc"))
        self._choice(g, "Quality", "", "quality", QUALITIES, tc.get("quality", "balanced"))
        self.caps_row = action_row("Detected encoders", "Detecting…", "video-display-symbolic")
        detect = Gtk.Button(label="Detect Again", valign=Gtk.Align.CENTER)
        detect.connect("clicked", self._detect)
        self.caps_row.add_suffix(detect)
        g.add(self.caps_row)
        self.saved_row = action_row("Space freed on phones so far", "")
        g.add(self.saved_row)
        self.add(g)

        self.queue = Adw.PreferencesGroup(title="Queue")
        retry = Gtk.Button(label="Retry Failed", valign=Gtk.Align.CENTER)
        retry.connect("clicked", lambda *_: self.core.transcoder.retry_failed())
        self.queue.set_header_suffix(retry)
        self.add(self.queue)
        self.section = Section(self.queue)
        self.job_rows: dict[str, tuple] = {}

    def _choice(self, group, title, subtitle, key, options, current):
        row = combo_row(title, subtitle, [label for _v, label in options])
        values = [v for v, _l in options]
        row.set_selected(values.index(current) if current in values else 0)
        row.connect("notify::selected", lambda r, _p: self._set(key, values[r.get_selected()]))
        group.add(row)

    def _set(self, key, value):
        self.core.config.update(lambda d: d["transcode"].__setitem__(key, value))
        self.core.transcoder.wake.set()

    def _detect(self, *_):
        self.caps_row.set_subtitle("Detecting…")

        def work():
            self.core.transcoder.detect(force=True)
            GLib.idle_add(self.refresh)
        threading.Thread(target=work, daemon=True).start()

    def refresh(self):
        tr = self.core.transcoder
        if tr.caps is not None:
            self.caps_row.set_subtitle(tr.available_summary())
        st = tr.status()
        self.saved_row.set_subtitle(human(st["saved_bytes"]))
        jobs = st["jobs"]

        def make():
            self.job_rows = {}
            if not jobs:
                return [action_row("Nothing to convert", "4K videos appear here after a phone backs them up.")]
            rows = []
            for j in jobs:
                row = action_row(j["path"].rsplit("/", 1)[-1], "", "video-x-generic-symbolic")
                row.set_subtitle_lines(3)
                bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=120)
                row.add_suffix(bar)
                self.job_rows[j["orig_sha256"]] = (row, bar)
                rows.append(row)
            return rows

        self.section.rebuild(tuple((j["orig_sha256"], j["state"]) for j in jobs), make)
        cur = st["current"]
        for j in jobs:
            row, bar = self.job_rows.get(j["orig_sha256"], (None, None))
            if not row:
                continue
            text = STATE_TEXT.get(j["state"], j["state"])
            progress = j["progress"] or 0
            if j["state"] == "running" and cur and cur.get("path") == j["path"]:
                progress = cur["progress"]
                text = f"Converting {cur['from']} → {cur['to']} with {cur['encoder']} · {progress * 100:.0f}%"
            elif j["state"] == "done" and j["out_size"]:
                text += f"\n{human(j['orig_size'] or 0)} → {human(j['out_size'])} ({j['encoder']})"
            elif j["state"] == "failed" and j["error"]:
                text += ": " + j["error"].splitlines()[-1][:200]
            row.set_subtitle(f"{j['device'] or ''} · {text}")
            bar.set_visible(j["state"] in ("running", "done"))
            bar.set_fraction(1.0 if j["state"] == "done" else progress)


# ================================================================ activity

class ActivityPage(Gtk.ScrolledWindow):
    ICONS = {"error": "dialog-error-symbolic", "warning": "dialog-warning-symbolic"}

    def __init__(self, win: MainWindow):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.win = win
        clamp = Adw.Clamp(maximum_size=800, margin_top=18, margin_bottom=18, margin_start=12, margin_end=12)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"],
                                valign=Gtk.Align.START)
        clamp.set_child(self.list)
        self.set_child(clamp)
        self.count = 0
        for e in reversed(win.core.events.recent(200)):
            self.add_event(e["ts"], e["level"], e["message"], e["device"])

    def add_event(self, ts, level, message, device):
        row = action_row(message, when(ts) + (f" · {device}" if device else ""))
        row.set_title_lines(0)
        row.add_prefix(Gtk.Image.new_from_icon_name(self.ICONS.get(level, "emblem-ok-symbolic")))
        self.list.prepend(row)
        self.count += 1
        if self.count > 400:
            last = self.list.get_row_at_index(self.count - 1)
            if last:
                self.list.remove(last)
                self.count -= 1

    def refresh(self):
        pass
