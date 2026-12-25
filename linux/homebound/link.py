"""Phone link: the live connection between a paired phone and the desktop app.

While the phone is at home it keeps one request open (`GET /api/v1/link/stream`) on which the PC sends
it small JSON messages; the phone answers and reports news with `POST /api/v1/link/events`.  Files go
through separate requests.  The phone always calls the PC, so nothing listens on the phone, and all of
it uses the pinned TLS connection and the key from pairing.  See docs/PROTOCOL.md.

What the phone reports (notifications, messages, calls) is only kept in memory.
"""

from __future__ import annotations

import collections
import itertools
import os
import queue
import secrets
import shutil
import threading
import time
from pathlib import Path

from .storage import safe_component

PING_SECONDS = 40          # keeps the connection (and Wi-Fi routers' tables) alive
REQUEST_TIMEOUT = 25
MAX_NOTIFICATIONS = 200
PICTURE_TIMEOUT = 120      # the phone fetches the picture and makes it smaller before it answers
MAX_PICTURE = 30 << 20     # the phone reads it into its memory
MAX_TEXT = 1 << 20         # clipboard texts, messages
_CLOSE = object()


class LinkError(Exception):
    """A message that can be shown to the user."""


def unique_path(folder: Path, name: str) -> Path:
    """A path in `folder` that doesn't exist yet: photo.jpg, photo (2).jpg, ..."""
    name = safe_component(name.replace("\\", "/").rsplit("/", 1)[-1])
    path, stem, i = folder / name, Path(name), 2
    while path.exists() or path.with_name(path.name + ".part").exists():
        path = folder / f"{stem.stem} ({i}){stem.suffix}"
        i += 1
    return path


def same_number(a: str, b: str) -> bool:
    """The same phone number, written with or without its country code: +49 170 1234567, 0170 1234567.
    When in doubt it says no: a text to the wrong person is worse than a conversation shown as new."""
    a, b = ("".join(c for c in n if c.isdigit()).lstrip("0") for n in (a, b))
    short, long = sorted((a, b), key=len)
    return bool(short) and (short == long or len(short) >= 7 and long.endswith(short))


def _percent(value) -> int | None:
    return value if isinstance(value, int) and 0 <= value <= 100 else None


class Session:
    """One connected phone."""

    def __init__(self, device_id: str, name: str):
        self.device_id, self.name = device_id, name
        self.queue: queue.Queue = queue.Queue(maxsize=1000)
        self.since = time.time()
        self.info: dict = {}                 # features the phone offers and what it still lacks permission for
        self.battery: dict | None = None
        self.devices: list[dict] = []        # Bluetooth devices connected to the phone
        self.media: list[dict] = []
        self.call: dict | None = None
        self.notifications: collections.OrderedDict[str, dict] = collections.OrderedDict()
        self.icons: dict[str, str] = {}      # app package -> PNG, base64

    def feature(self, name: str) -> bool:
        return self.info.get("features", {}).get(name) is True


class LinkManager:
    def __init__(self, core):
        self.core = core
        self.enabled = False                 # the desktop app turns it on; a server without a screen doesn't
        self.download_dir: Path | None = None
        self.listeners: list = []            # fn(kind, device_id, data), called from any thread
        self._sessions: dict[str, Session] = {}
        self._pending: dict[str, tuple[str, threading.Event, dict]] = {}
        self.transfers: collections.OrderedDict[str, dict] = collections.OrderedDict()
        self._lock = threading.RLock()
        self._ids = itertools.count(1)

    # --------------------------------------------------------------- sessions
    def session(self, device_id: str) -> Session | None:
        with self._lock:
            return self._sessions.get(device_id)

    def overview(self) -> list[dict]:
        """The connected phones and what is connected to them, for the desktop's own device list."""
        with self._lock:
            sessions = list(self._sessions.values())
        return [{"id": s.device_id, "name": s.name, "battery": s.battery["level"] if s.battery else None,
                 "devices": s.devices} for s in sessions]

    def connected(self) -> list[str]:
        with self._lock:
            return list(self._sessions)

    def _emit(self, kind: str, device_id: str, data: dict | None = None) -> None:
        for cb in list(self.listeners):
            try:
                cb(kind, device_id, data or {})
            except Exception:  # noqa: BLE001 - a listener must not break the connection
                pass

    def stream(self, dev: dict, gone=lambda: False):
        """Messages for the phone, until it disconnects (`gone()`).  A new connection replaces an older one."""
        s = Session(dev["id"], dev["name"])
        with self._lock:
            old = self._sessions.get(dev["id"])
            self._sessions[dev["id"]] = s
        if old:
            self._close(old)
        self._emit("connected", dev["id"])
        try:
            yield {"type": "welcome", "name": self.core.config.get("server_name")}
            quiet = time.monotonic()
            while True:
                try:
                    msg = s.queue.get(timeout=2)
                except queue.Empty:
                    if gone():
                        return
                    if time.monotonic() - quiet < PING_SECONDS:
                        continue
                    msg = {"type": "ping"}
                quiet = time.monotonic()
                if msg is _CLOSE:
                    return
                yield msg
        finally:
            with self._lock:
                current = self._sessions.get(dev["id"]) is s
                if current:
                    del self._sessions[dev["id"]]
            if current:
                self._fail_pending(dev["id"])
                self._emit("disconnected", dev["id"])

    @staticmethod
    def _close(s: Session) -> None:
        try:
            s.queue.put_nowait(_CLOSE)
        except queue.Full:
            while True:                      # nobody reads it anymore; make room for the end marker
                try:
                    s.queue.get_nowait()
                except queue.Empty:
                    break
            s.queue.put_nowait(_CLOSE)

    def drop(self, device_id: str) -> None:
        """Ends a phone's connection (it was unpaired)."""
        s = self.session(device_id)
        if s:
            self._close(s)

    def stop(self) -> None:
        self.enabled = False
        for device_id in self.connected():
            self.drop(device_id)

    # ------------------------------------------------------------ PC -> phone
    def send(self, device_id: str, type_: str, **fields) -> None:
        s = self.session(device_id)
        if not s:
            raise LinkError("The phone is not connected.")
        try:
            s.queue.put_nowait({"type": type_, **fields})
        except queue.Full:
            raise LinkError("The phone is not answering.") from None

    def request(self, device_id: str, type_: str, timeout: float = REQUEST_TIMEOUT, **fields) -> dict:
        """Asks the phone something and waits for the answer.  Not for the GUI thread."""
        rid, done, box = f"r{next(self._ids)}", threading.Event(), {}
        with self._lock:
            self._pending[rid] = (device_id, done, box)
        try:
            self.send(device_id, type_, id=rid, **fields)
            if not done.wait(timeout):
                raise LinkError("The phone did not answer in time.")
        finally:
            with self._lock:
                self._pending.pop(rid, None)
        if box.get("error"):
            raise LinkError(str(box["error"])[:300])
        return box

    def _fail_pending(self, device_id: str) -> None:
        with self._lock:
            waiting = [p for p in self._pending.values() if p[0] == device_id]
        for _dev, done, box in waiting:
            box["error"] = "The phone disconnected."
            done.set()
        for t in list(self.transfers.values()):
            if t["device_id"] == device_id and t["state"] == "waiting":
                t.update(state="failed", error="The phone disconnected.")

    # ------------------------------------------------------------ phone -> PC
    def handle(self, dev: dict, events: list) -> None:
        s = self.session(dev["id"])
        for e in events[:500]:
            if not isinstance(e, dict):
                continue
            kind = e.get("type")
            if kind == "reply":
                with self._lock:
                    p = self._pending.get(str(e.get("to")))
                if p and p[0] == dev["id"]:  # a phone can only answer what was asked of it
                    p[2].update(e)
                    p[1].set()
                continue
            if s is None:
                continue
            fn = getattr(self, "_on_" + str(kind).replace(".", "_"), None)
            if fn:
                fn(s, e)

    def _on_info(self, s: Session, e: dict):
        s.info = e
        self._emit("info", s.device_id, e)

    def _on_battery(self, s: Session, e: dict):
        s.battery = {"level": int(e.get("level", 0)), "charging": bool(e.get("charging"))}
        self._emit("battery", s.device_id, s.battery)

    def _on_devices(self, s: Session, e: dict):
        items = e.get("items")
        s.devices = [{"name": str(d["name"])[:100], "kind": str(d.get("kind", ""))[:20], "battery": _percent(d.get("battery"))}
                     for d in (items if isinstance(items, list) else [])[:20] if isinstance(d, dict) and d.get("name")]
        self._emit("devices", s.device_id)

    def _on_media(self, s: Session, e: dict):
        s.media = [p for p in e.get("players", []) if isinstance(p, dict)][:10]
        self._emit("media", s.device_id)

    def _on_icon(self, s: Session, e: dict):
        png = str(e.get("png", ""))
        if len(png) < 200_000 and len(s.icons) < 500:
            s.icons[str(e.get("package"))] = png

    @staticmethod
    def _notification(n: dict) -> dict:
        return {
            "key": str(n.get("key", ""))[:500], "package": str(n.get("package", ""))[:200],
            "app": str(n.get("app", ""))[:100], "title": str(n.get("title", ""))[:300],
            "text": str(n.get("text", ""))[:4000], "time": float(n.get("time") or 0) / 1000,
            "silent": bool(n.get("silent")), "dismissable": bool(n.get("dismissable", True)),
            "reply": str(n["reply"])[:100] if n.get("reply") else "",
            "actions": [str(a)[:60] for a in n.get("actions", [])][:5],
        }

    def _on_notifications(self, s: Session, e: dict):
        """Everything on the phone's screen right now, sent after connecting."""
        items = [self._notification(n) for n in e.get("items", []) if isinstance(n, dict)]
        s.notifications = collections.OrderedDict((n["key"], n) for n in items[-MAX_NOTIFICATIONS:])
        self._emit("notifications", s.device_id)

    def _on_notification(self, s: Session, e: dict):
        n = self._notification(e)
        old = s.notifications.pop(n["key"], None)
        s.notifications[n["key"]] = n
        while len(s.notifications) > MAX_NOTIFICATIONS:
            s.notifications.popitem(last=False)
        # An app that updates its notification without changing the words shouldn't make a sound again.
        same = old is not None and (old["title"], old["text"]) == (n["title"], n["text"])
        self._emit("notification", s.device_id, {**n, "repeat": same})

    def _on_notification_removed(self, s: Session, e: dict):
        if s.notifications.pop(str(e.get("key")), None):
            self._emit("notification.removed", s.device_id, {"key": str(e.get("key"))})

    def _on_sms_changed(self, s: Session, e: dict):
        self._emit("sms.changed", s.device_id)

    def _on_sms_status(self, s: Session, e: dict):
        """The mobile network's answer to a text or picture that was sent from here."""
        self._emit("sms.status", s.device_id, {**{k: str(e.get(k) or "")[:300] for k in ("state", "number", "name", "text", "error")},
                                               "picture": e.get("picture") is True})

    def _on_call(self, s: Session, e: dict):
        state = str(e.get("state"))
        s.call = None if state == "idle" else {"state": state, "name": str(e.get("name") or "")[:100],
                                               "number": str(e.get("number") or "")[:50]}
        self._emit("call", s.device_id, {"state": state, "name": str(e.get("name") or "")[:100],
                                         "number": str(e.get("number") or "")[:50], "missed": bool(e.get("missed"))})

    def _on_clipboard(self, s: Session, e: dict):
        text = str(e.get("text", ""))[:MAX_TEXT]
        if text:
            self._emit("clipboard", s.device_id, {"text": text})

    def _on_share(self, s: Session, e: dict):
        text = str(e.get("text", ""))[:MAX_TEXT]
        if text:
            self._emit("share", s.device_id, {"text": text})

    # ----------------------------------------------------------------- files
    def folder(self) -> Path:
        d = self.download_dir or Path.home() / "Downloads"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _transfer(self, device_id: str, direction: str, name: str, size: int, **extra) -> dict:
        t = {"id": secrets.token_urlsafe(12), "device_id": device_id, "direction": direction, "name": name,
             "size": size, "done": 0, "state": "waiting", "error": "", "path": None, "started": time.time(), **extra}
        with self._lock:
            self.transfers[t["id"]] = t
            for old in [k for k, v in self.transfers.items() if v["state"] in ("done", "failed")][:-50]:
                del self.transfers[old]
        return t

    def _finish(self, t: dict, error: str = "") -> None:
        t.update(state="failed" if error else "done", error=error)
        self._emit("transfer", t["device_id"], t)

    def offer_file(self, device_id: str, path: Path, folder: str = "", name: str = "", mtime: float = 0, sha256: str = "",
                   size: int = -1, stored: bool = False) -> dict:
        """Sends a file to the phone: into its Download folder, or into `folder` (a phone path).
        mtime: the date it gets there.  sha256: don't store it when the phone has exactly this file in that place.
        stored: `path` is a file of the backup with `size` bytes, which may be encrypted."""
        path = Path(path)
        if not path.is_file():
            raise LinkError("Only files can be sent, not folders.")
        t = self._transfer(device_id, "out", name or path.name, size if stored else path.stat().st_size, path=str(path),
                           stored=stored)
        extra = {k: v for k, v in (("mtime", mtime), ("sha256", sha256)) if v}
        try:
            self.send(device_id, "file", transfer=t["id"], name=t["name"], size=t["size"], folder=folder, **extra)
        except LinkError as e:
            self._finish(t, str(e))
            raise
        self._emit("transfer", device_id, t)
        return t

    def fetch_file(self, device_id: str, phone_path: str, size: int = 0, folder: Path | None = None) -> dict:
        """Asks the phone for one of its files.  Not for the GUI thread."""
        return self._fetch(device_id, phone_path.rsplit("/", 1)[-1], size, folder, "files.get", path=phone_path)

    def fetch_picture(self, device_id: str, picture: str, name: str, folder: Path | None = None) -> dict:
        """Saves a picture from a message as it is on the phone.  Not for the GUI thread."""
        return self._fetch(device_id, name, 0, folder, "sms.picture", picture=picture)

    def send_picture(self, device_id: str, number: str, text: str, key: str, path: Path) -> dict:
        """Sends a picture message.  The phone makes the picture as small as the mobile network wants it, and answers
        when Android has it; whether it was sent comes later, as "sms.status".  Not for the GUI thread."""
        path = Path(path)
        size = path.stat().st_size if path.is_file() else 0
        if not size:
            raise LinkError("This picture can't be read.")
        if size > MAX_PICTURE:
            raise LinkError(f"This picture is too large for a message (more than {MAX_PICTURE >> 20} MB).")
        t = self._transfer(device_id, "out", path.name, size, path=str(path))
        try:
            reply = self.request(device_id, "mms.send", timeout=PICTURE_TIMEOUT, number=number, text=text, key=key,
                                 transfer=t["id"], size=size)
        except LinkError as e:
            self._finish(t, str(e))
            raise
        t["done"] = size
        self._finish(t)
        return reply

    def _fetch(self, device_id: str, name: str, size: int, folder: Path | None, type_: str, **fields) -> dict:
        t = self._transfer(device_id, "in", name, size, folder=folder)
        self._emit("transfer", device_id, t)
        try:
            self.request(device_id, type_, transfer=t["id"], **fields)
        except LinkError as e:
            if t["state"] == "waiting":
                self._finish(t, str(e))
            raise
        return t

    def announce(self, dev: dict, name: str, size: int) -> dict:
        """The phone wants to send a file on its own ("Share" -> Proto-link)."""
        return self._transfer(dev["id"], "in", str(name or "file")[:300], max(0, int(size or 0)), folder=None,
                              shared=True)

    def transfer(self, dev: dict, tid: str, direction: str) -> dict:
        with self._lock:
            t = self.transfers.get(tid)
        if not t or t["device_id"] != dev["id"] or t["direction"] != direction or t["state"] not in ("waiting", "active"):
            raise LinkError("This file transfer doesn't exist or has ended.")
        return t

    def receive(self, dev: dict, tid: str, length: int, stream) -> dict:
        """Stores a file sent by the phone.  It gets its final name only when it is complete."""
        t = self.transfer(dev, tid, "in")
        if t["state"] == "active":
            raise LinkError("This file is already being sent.")
        t.update(state="active", size=length)
        folder = t.get("folder") or self.folder()
        part = None
        try:
            if shutil.disk_usage(folder).free < length + (100 << 20):
                raise LinkError("There is not enough free space on this PC.")
            with self._lock:
                dest = unique_path(folder, t["name"])
                part = dest.with_name(dest.name + ".part")
                part.touch()
            with open(part, "wb") as f:
                while t["done"] < length:
                    chunk = stream.read(min(1 << 20, length - t["done"]))
                    if not chunk:
                        raise LinkError("The connection was interrupted.")
                    f.write(chunk)
                    t["done"] += len(chunk)
                    self._emit("transfer", dev["id"], t)
                f.flush()
                os.fsync(f.fileno())
            os.replace(part, dest)
            t["path"] = str(dest)
            self._finish(t)
            return t
        except (LinkError, OSError) as e:
            if part:
                part.unlink(missing_ok=True)
            self._finish(t, str(e))
            raise LinkError(str(e)) from e

    def outgoing(self, dev: dict, tid: str) -> dict:
        t = self.transfer(dev, tid, "out")
        t["state"] = "active"
        return t

    def interrupted(self, t: dict) -> None:
        """The phone stopped fetching a file we offered."""
        if t["state"] == "active":
            self._finish(t, "The connection was interrupted.")

    def file_result(self, dev: dict, tid: str, error: str = "") -> None:
        """The phone says whether it has stored a file we offered."""
        t = self.transfer(dev, tid, "out")
        if not error:
            t["done"] = t["size"]
        self._finish(t, error[:300])
