"""Tells the user when a newer version is out.

Once a day the PC asks GitHub for the list of releases, like opening the Releases page in a browser: nothing about the
user, the phones or this installation is sent.  Phones never ask themselves; the PC tells them at each backup.  Nothing is
downloaded or installed, the user gets a link.  `check_updates` in the settings turns it off."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.request

from . import APP_NAME, RELEASES_API, RELEASES_PAGE, VERSION

DAY, HOUR = 86400, 3600
FIRST = 120         # seconds after the start: the network may still be coming up
FILES = (".apk", ".flatpak")  # a release counts once both can be downloaded


def number(version) -> tuple[int, ...] | None:
    """"v1.3.0" -> (1, 3, 0).  Anything else, such as a test tag, is None."""
    m = re.fullmatch(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", version if isinstance(version, str) else "")
    return tuple(map(int, m.groups())) if m else None


def newest(releases) -> str | None:
    """The highest version in GitHub's answer.  Pre-releases count: during the alpha there is nothing else."""
    found = []
    for r in releases if isinstance(releases, list) else []:
        n = number(str(r.get("tag_name"))) if isinstance(r, dict) else None
        names = [str(a.get("name")) for a in (r.get("assets") or []) if isinstance(a, dict)] if n else []
        if n and not r.get("draft") and all(any(x.endswith(f) for x in names) for f in FILES):
            found.append(n)
    return ".".join(map(str, max(found))) if found else None


def fetch() -> list:
    q = urllib.request.Request(RELEASES_API, headers={"User-Agent": APP_NAME, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(q, timeout=20) as r:
        return json.loads(r.read(4_000_000))


class Updates:
    def __init__(self, core):
        self.core = core
        self.listeners: list = []   # fn(version): show it once
        self._lock = threading.Lock()
        self._next = time.time() + FIRST
        row = core.db.one("SELECT value FROM meta WHERE key='updates'")
        try:
            # newest: the last answer, checked: when, told: the version the user was told about, seen: ... has looked at
            self._state: dict = dict(json.loads(row["value"])) if row else {}
        except (ValueError, TypeError):
            self._state = {}

    # ------------------------------------------------------------- answers
    def enabled(self) -> bool:
        return bool(self.core.config.get("check_updates", True))

    def available(self) -> str | None:
        """The version that is newer than this one."""
        v = self._state.get("newest")
        return v if self.enabled() and (number(v) or ()) > number(VERSION) else None

    def for_phones(self) -> str:
        """The newest version the PC knows of, at least its own: the phone compares it with what it has."""
        return self.available() or VERSION

    def page(self) -> str:
        return f"{RELEASES_PAGE}/tag/v{self.available()}" if self.available() else RELEASES_PAGE

    def unseen(self) -> bool:
        return bool(self.available()) and self._state.get("seen") != self.available()

    def status(self) -> dict:
        return {"enabled": self.enabled(), "version": self.available(), "page": self.page(), "checked": self._state.get("checked")}

    # ---------------------------------------------------------------- work
    def seen(self) -> None:
        """The user opened the page."""
        self._save(seen=self.available())

    def due(self, now: float) -> bool:
        checked = self._state.get("checked") or 0
        # "now < checked": the clock was wrong before
        return self.enabled() and now >= self._next and (now < checked or now - checked >= DAY)

    def look(self) -> None:
        """Called every minute; asks GitHub when it is time, without holding up the caller."""
        now = time.time()
        if self.due(now):
            self._next = now + HOUR  # if it fails, e.g. without internet
            threading.Thread(target=self.check, daemon=True, name="updates").start()

    def check(self) -> bool:
        """Asks now.  False: GitHub couldn't be reached, which isn't worth bothering the user with."""
        with self._lock:
            try:
                found = newest(fetch())
            except Exception:  # noqa: BLE001 - offline, blocked, too many requests, not JSON ...
                return False
            self._save(checked=time.time(), **({"newest": found} if found else {}))
            v = self.available()
            tell = bool(v) and self._state.get("told") != v
            if tell:
                self._save(told=v)
        if tell:
            self.core.events.log(f"{APP_NAME} {v} is out (this is {VERSION}). Get it at {self.page()}")
            for cb in list(self.listeners):
                try:
                    cb(v)
                except Exception:  # noqa: BLE001
                    pass
        return True

    def _save(self, **changes) -> None:
        self._state = {**self._state, **changes}
        self.core.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('updates', ?)", (json.dumps(self._state),))
