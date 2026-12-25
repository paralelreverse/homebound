"""GTK 4 / libadwaita application.  The backup server runs inside this process;
closing the window keeps it running in the background."""

from __future__ import annotations

import json
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .. import ALPHA_TEXT, ALPHA_TITLE, APP_ID, APP_NAME, VERSION  # noqa: E402
from ..core import HomeboundCore  # noqa: E402
from ..link import LinkError  # noqa: E402
from . import background  # noqa: E402


# ProtOS shows the phone and its headphones, watch and so on in the corner panel. It asks here.
DEVICES_PATH = "/io/github/homebound/Devices"
DEVICES = Gio.DBusNodeInfo.new_for_xml("""<node><interface name="io.github.homebound.Devices">
  <method name="List"><arg type="s" direction="out"/></method>
  <signal name="Changed"/>
</interface></node>""").interfaces[0]


class HomeboundApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.core: HomeboundCore | None = None
        self.window = None
        self._alpha_open = False
        self.add_main_option("background", ord("b"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start without opening a window", None)

    # ---------------------------------------------------------- for the desktop
    def do_dbus_register(self, connection, object_path):
        if not Adw.Application.do_dbus_register(self, connection, object_path):
            return False
        connection.register_object(DEVICES_PATH, DEVICES, self._on_devices_call, None, None)
        return True

    def _on_devices_call(self, _connection, _sender, _path, _interface, _method, _args, invocation):
        phones = self.core.link.overview() if self.core else []
        invocation.return_value(GLib.Variant("(s)", (json.dumps(phones),)))

    # ------------------------------------------------------------ lifecycle
    def do_startup(self):
        Adw.Application.do_startup(self)
        self.core = HomeboundCore()
        self.core.events.listeners.append(self._on_event_thread)
        self.core.alerts.listeners.append(lambda alert, on: GLib.idle_add(self._on_alert, alert, on))
        self.core.updates.listeners.append(lambda version: GLib.idle_add(self._on_new_version, version))
        self.core.link.listeners.append(lambda *a: GLib.idle_add(self._on_link, *a))
        self.core.link.enabled = bool(self.core.config.get("alpha_accepted"))
        downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        if downloads:
            self.core.link.download_dir = Path(downloads)
        self.core.start()
        for name, cb, accels in (("quit", self._quit, ["<primary>q"]),
                                 ("about", self._about, []),
                                 ("pair", lambda *a: self._show(pair=True), []),
                                 ("new-version", lambda *a: self.open_new_version(), []),
                                 ("backup", lambda *a: (self._show(), self.window.open_backup()), [])):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", cb)
            self.add_action(action)
            if accels:
                self.set_accels_for_action(f"app.{name}", accels)
        for name, cb in (("page", self._show_page), ("phone", self._ask_phone), ("copy", self._copy), ("open", self._open)):
            action = Gio.SimpleAction.new(name, GLib.VariantType("s"))
            action.connect("activate", lambda _a, value, cb=cb: cb(value.get_string()))
            self.add_action(action)
        # The server must keep running after the window is closed.
        self.hold()
        if self.core.config.get("alpha_accepted"):
            self._set_up_autostart()

    def _set_up_autostart(self):
        if self.core.config.get("run_in_background", True):
            background.set_autostart(True)

    def do_command_line(self, cmdline):
        opts = cmdline.get_options_dict().end().unpack()
        if "background" not in opts:
            self.activate()
        return 0

    def do_activate(self):
        self._show()

    def do_shutdown(self):
        if self.core:
            self.core.stop()
        Adw.Application.do_shutdown(self)

    def _show(self, pair: bool = False):
        from .window import MainWindow
        if self.window is None:
            self.window = MainWindow(self)
        self.window.present()
        if not self.core.config.get("alpha_accepted"):
            self._show_alpha_notice()
        elif pair:
            self.window.open_pairing()

    def _show_alpha_notice(self):
        """Nothing can be used before the user accepts; declining closes the app."""
        if self._alpha_open:
            return
        self._alpha_open = True
        dialog = Adw.AlertDialog(heading=ALPHA_TITLE, body="\n\n".join(ALPHA_TEXT))
        dialog.add_response("close", "Close Proto-link")
        dialog.add_response("accept", "I Understand and Accept")
        dialog.set_response_appearance("accept", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("close")
        dialog.connect("response", self._on_alpha_response)
        dialog.present(self.window)

    def _on_alpha_response(self, _dialog, response):
        self._alpha_open = False
        if response == "accept":
            self.core.config.update(lambda d: d.update(alpha_accepted=True))
            self.core.link.enabled = True
            self._set_up_autostart()
        else:
            self.quit()

    def window_closed(self):
        self.window = None
        self._alpha_open = False
        # Don't keep running in the background for someone who never accepted the notice.
        if not self.core.config.get("run_in_background", True) or not self.core.config.get("alpha_accepted"):
            self.quit()

    def _quit(self, *_):
        self.quit()

    def _about(self, *_):
        about = Adw.AboutDialog(
            application_name=APP_NAME, application_icon=APP_ID, version=VERSION,
            developer_name="Proto-link contributors", license_type=Gtk.License.GPL_3_0,
            comments="The app that unites all of your devices: your phone's messages, notifications, calls and "
                     "files on this PC, and a backup whenever it comes home.")
        about.present(self.window)

    # --------------------------------------------------------- notifications
    def _on_event_thread(self, ts, level, device_id, message):
        GLib.idle_add(self._on_event, level, message)

    def _on_event(self, level, message):
        if self.window:
            self.window.on_event(level, message)
        if message.startswith(("Backup finished", "Paired ")) or level == "error":
            n = Gio.Notification.new(APP_NAME)
            n.set_body(message)
            self.send_notification(None, n)  # clicking it activates (opens) the app
        return False

    def _on_alert(self, alert, on):
        """Something stops backups (on), or doesn't any more."""
        if on:
            n = Gio.Notification.new(alert["title"])
            n.set_body(alert["text"])
            n.set_priority(Gio.NotificationPriority.HIGH)
            n.set_default_action_and_target("app.page", GLib.Variant("s", alert["page"]))
            self.send_notification(f"alert:{alert['id']}", n)
        else:
            self.withdraw_notification(f"alert:{alert['id']}")
        return False

    def _on_new_version(self, version):
        n = Gio.Notification.new(f"{APP_NAME} {version} is out")
        n.set_body("Click to see what is new and to download it.")
        n.set_default_action("app.new-version")
        self.send_notification("new-version", n)
        return False

    def open_new_version(self):
        page = self.core.updates.page()

        def opened(launcher, result):
            try:
                launcher.launch_finish(result)
            except GLib.Error as e:
                if not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self._show()
                    self.window.toast("The browser didn't open", "Copy Address", lambda: self.window.get_clipboard().set(page))
                return
            self.core.updates.seen()  # the banner goes; the button on the Phones page stays
            self.withdraw_notification("new-version")
            if self.window:
                self.window.refresh()
        Gtk.UriLauncher.new(page).launch(self.window, None, opened)

    # ------------------------------------------------------------ phone link
    def _on_link(self, kind, device_id, data):
        """News from a phone: tells the window, and shows a pop-up when it matters."""
        if self.window:
            self.window.on_link(kind, device_id, data)
        if kind in ("connected", "disconnected", "battery", "devices") and self.get_dbus_connection():
            self.get_dbus_connection().emit_signal(None, DEVICES_PATH, DEVICES.name, "Changed", None)
        name = next((d["name"] for d in self.core.db.query("SELECT name FROM devices WHERE id=?", (device_id,))), "phone")
        settings = self.core.config.get("link")
        if kind == "notification":
            if data["silent"] or data["repeat"] or not settings["notifications"] or data["package"] in settings["muted_apps"]:
                return False
            n = Gio.Notification.new(data["title"] or data["app"])
            n.set_body("\n".join(t for t in (data["text"][:400], f"{data['app']} · {name}") if t))
            n.set_default_action_and_target("app.page", GLib.Variant("s", "notifications"))
            if data["reply"]:
                n.add_button_with_target(data["reply"], "app.page", GLib.Variant("s", "notifications"))
            for i, title in enumerate(data["actions"][:2]):
                n.add_button_with_target(title, "app.phone", GLib.Variant("s", json.dumps(
                    [device_id, "notification.action", {"key": data["key"], "index": i}])))
            self.send_notification(f"{device_id}:{data['key']}", n)
        elif kind == "notification.removed":
            self.withdraw_notification(f"{device_id}:{data['key']}")
        elif kind == "call":
            if data["state"] == "ringing":
                n = Gio.Notification.new(data["name"] or data["number"] or "Unknown number")
                n.set_body(f"Is calling · {name}")
                n.set_priority(Gio.NotificationPriority.URGENT)
                n.add_button_with_target("Silence", "app.phone", GLib.Variant("s", json.dumps([device_id, "call.silence", {}])))
                self.send_notification(f"{device_id}:call", n)
            else:
                self.withdraw_notification(f"{device_id}:call")
        elif kind == "sms.status" and data["state"] == "failed":
            title = f"Your {'picture' if data['picture'] else 'text'} to {data['name'] or data['number']} was not sent"
            if self.window and self.window.is_active():
                self.window.toast(f"{title}. {data['error']}")
            else:
                n = Gio.Notification.new(title)
                n.set_body("\n".join(t for t in (data["error"], data["text"]) if t))
                n.set_priority(Gio.NotificationPriority.HIGH)
                n.set_default_action_and_target("app.page", GLib.Variant("s", "messages"))
                self.send_notification(None, n)
        elif kind in ("clipboard", "share"):
            self._text_from_phone(data["text"], name)
        elif kind == "transfer" and data["state"] == "done" and data.get("shared"):
            n = Gio.Notification.new(f"File from {name}")
            n.set_body(Path(data["path"]).name)
            n.set_default_action_and_target("app.open", GLib.Variant("s", data["path"]))
            self.send_notification(data["id"], n)
        return False

    def _text_from_phone(self, text: str, name: str):
        from .link_pages import shared_link
        if self.window and self.window.is_active():
            self.window.get_clipboard().set(text)
            self.window.toast(f"Text from {name} copied")
            return
        # Wayland only lets the app in front use the clipboard, so offer it.
        n = Gio.Notification.new(f"Text from {name}")
        n.set_body(text[:300])
        n.set_default_action_and_target("app.copy", GLib.Variant("s", text))
        n.add_button_with_target("Copy", "app.copy", GLib.Variant("s", text))
        if shared_link(text):
            n.add_button_with_target("Open Link", "app.open", GLib.Variant("s", shared_link(text)))
        self.send_notification("text", n)

    def _show_page(self, name):
        self._show()
        if name in self.window.pages:
            self.window.show_page(name)

    def _ask_phone(self, what):
        device_id, type_, fields = json.loads(what)
        try:
            self.core.link.send(device_id, type_, **fields)
        except LinkError:
            pass                             # it left; its notification is gone as well

    def _copy(self, text):
        self._show()
        # The window needs a moment to come to the front before it may use the clipboard.
        GLib.timeout_add(300, lambda: (self.window.get_clipboard().set(text), self.window.toast("Copied")) and False)

    def _open(self, target):
        if target.startswith(("https://", "http://")):
            Gtk.UriLauncher.new(target).launch(self.window, None, None)
        elif Path(target).is_file():
            Gtk.FileLauncher.new(Gio.File.new_for_path(target)).launch(self.window, None, None)


def run_gui(argv: list[str]) -> int:
    app = HomeboundApp()
    return app.run(argv)
