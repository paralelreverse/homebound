"""GTK 4 / libadwaita application.  The backup server runs inside this process;
closing the window keeps it running in the background."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .. import ALPHA_TEXT, ALPHA_TITLE, APP_ID, APP_NAME, VERSION  # noqa: E402
from ..core import HomeboundCore  # noqa: E402
from . import background  # noqa: E402


class HomeboundApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.core: HomeboundCore | None = None
        self.window = None
        self._alpha_open = False
        self.add_main_option("background", ord("b"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start without opening a window", None)

    # ------------------------------------------------------------ lifecycle
    def do_startup(self):
        Adw.Application.do_startup(self)
        self.core = HomeboundCore()
        self.core.events.listeners.append(self._on_event_thread)
        self.core.start()
        for name, cb, accels in (("quit", self._quit, ["<primary>q"]),
                                 ("about", self._about, []),
                                 ("pair", lambda *a: self._show(pair=True), [])):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", cb)
            self.add_action(action)
            if accels:
                self.set_accels_for_action(f"app.{name}", accels)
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
        dialog.add_response("close", "Close Mobile Link")
        dialog.add_response("accept", "I Understand and Accept")
        dialog.set_response_appearance("accept", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("close")
        dialog.connect("response", self._on_alpha_response)
        dialog.present(self.window)

    def _on_alpha_response(self, _dialog, response):
        self._alpha_open = False
        if response == "accept":
            self.core.config.update(lambda d: d.update(alpha_accepted=True))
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
            developer_name="Mobile Link contributors", license_type=Gtk.License.GPL_3_0,
            comments="Backs up your Android phone to this PC whenever it comes home, "
                     "keeps 4K originals here and gives the phone a small 1080p copy.")
        about.present(self.window)

    # --------------------------------------------------------- notifications
    def _on_event_thread(self, ts, level, device_id, message):
        GLib.idle_add(self._on_event, level, message)

    def _on_event(self, level, message):
        if self.window:
            self.window.on_event(level, message)
        if message.startswith(("Backup finished", "Paired new phone")) or level == "error":
            n = Gio.Notification.new(APP_NAME)
            n.set_body(message)
            self.send_notification(None, n)  # clicking it activates (opens) the app
        return False


def run_gui(argv: list[str]) -> int:
    app = HomeboundApp()
    return app.run(argv)
