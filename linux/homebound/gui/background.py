"""Run in the background and start at login.

Inside Flatpak this goes through the XDG Background portal, which creates the
autostart entry for us (and lets GNOME show the app under "Background Apps").
Outside Flatpak a regular ~/.config/autostart desktop file is written.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from gi.repository import Gio, GLib

from .. import APP_ID


def in_flatpak() -> bool:
    return os.path.exists("/.flatpak-info")


def set_autostart(enabled: bool, callback=None) -> None:
    if in_flatpak():
        _portal_request(enabled, callback)
    else:
        _desktop_file(enabled)
        if callback:
            callback(True)


def _portal_request(autostart: bool, callback) -> None:
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error:
        if callback:
            callback(False)
        return
    options = {
        "reason": GLib.Variant("s", "Receive phone backups whenever your phone comes home"),
        "autostart": GLib.Variant("b", autostart),
        "commandline": GLib.Variant("as", ["homebound", "--background"]),
        "dbus-activatable": GLib.Variant("b", False),
    }

    def done(conn, res, _data):
        ok = True
        try:
            conn.call_finish(res)
        except GLib.Error:
            ok = False
        if callback:
            callback(ok)

    bus.call("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
             "org.freedesktop.portal.Background", "RequestBackground",
             GLib.Variant("(sa{sv})", ("", options)), GLib.VariantType("(o)"),
             Gio.DBusCallFlags.NONE, -1, None, done, None)


def _desktop_file(enabled: bool) -> None:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart"
    path = base / f"{APP_ID}.desktop"
    if not enabled:
        path.unlink(missing_ok=True)
        return
    exe = shutil.which("homebound") or f"{sys.executable} -m homebound"
    base.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[Desktop Entry]\nType=Application\nName=Mobile Link\n"
        f"Exec={exe} --background\nIcon={APP_ID}\nX-GNOME-Autostart-enabled=true\nNoDisplay=true\n")
