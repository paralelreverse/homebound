"""Warnings about things that quietly stop backups: a phone that hasn't backed up for days, and backup or mirror drives
that are unplugged or full.

Once a minute the current problems are compared with the ones already known.  A new one is written to the activity log
and shown once (desktop pop-up, banner, admin page, and on the phones when it is about a drive), then again every week
while it lasts.  What was told is kept in the database, so a restart doesn't repeat it."""

from __future__ import annotations

import json
import os
import threading
import time

from .storage import GB

HOUR, DAY = 3600, 86400
REMIND = 7 * DAY
DRIVE_GRACE = 600    # after the PC starts or wakes up: time for drives to be mounted ...
PHONE_GRACE = HOUR   # ... and for phones to notice that the PC is back, and back up
FULL, LOW = 100_000_000, 10 * GB


def _days(seconds: float) -> str:
    n = int(seconds // DAY)
    return "1 day" if n == 1 else f"{n} days"


def _files(n: int) -> str:
    return "1 file" if n == 1 else f"{n:,} files"


def _names(labels: list[str]) -> str:
    return " and ".join(", ".join(f"“{l}”" for l in labels).rsplit(", ", 1))


class Alerts:
    def __init__(self, core):
        self.core = core
        self.listeners: list = []         # fn(alert, active): show a pop-up, or take it away again
        self.due = True                   # look again soon (something changed)
        self._active: list[dict] = []
        self._awake_since = self._last_look = time.time()
        self._lock = threading.Lock()
        row = core.db.one("SELECT value FROM meta WHERE key='alerts'")
        try:
            # id -> since (when the problem began, None = solved), told (when the user was last told), alert
            self._known: dict[str, dict] = json.loads(row["value"]) if row else {}
        except ValueError:
            self._known = {}

    # ------------------------------------------------------------- answers
    def current(self) -> list[dict]:
        """The problems to show now: {id, level, title, text, page}."""
        return list(self._active)

    def for_phones(self) -> list[dict]:
        """The ones about drives.  A server without a screen has no better way to be heard."""
        return [{k: a[k] for k in ("id", "title", "text")} for a in self._active if a["page"] == "storage"]

    def last_known(self) -> list[dict]:
        """For the command line, which runs next to the server."""
        return [k["alert"] for k in self._known.values() if k["since"] and k["told"]]

    # ---------------------------------------------------------------- work
    def look(self) -> None:
        with self._lock:
            now, self.due = time.time(), False
            if not 0 <= now - self._last_look < 5 * 60:
                self._awake_since = now  # the PC slept
            self._last_look = now
            before = json.dumps(self._known)
            active, tell = [], []
            found = {}
            for alert, lasts, wait in self._problems(now):
                found[alert["id"]] = alert
                known = self._known.setdefault(alert["id"], {"since": now, "told": 0})
                known["since"], known["alert"] = known["since"] or now, alert
                if now - known["since"] < lasts or (wait and not known["told"]):
                    continue
                active.append(alert)
                if now - known["told"] > REMIND and not wait:
                    known["told"] = now
                    tell.append(alert)
            gone = [k["alert"] for i, k in self._known.items() if i not in found and k["since"] and k["told"]]
            for i in [i for i in self._known if i not in found]:
                self._known[i]["since"] = None
                if now - self._known[i]["told"] > DAY:  # something that comes and goes is told once a day at most
                    del self._known[i]
            self._active = active
            after = json.dumps(self._known)
            if after != before:
                self.core.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('alerts', ?)", (after,))
        for alert in tell:
            self.core.events.log(f"{alert['title']}. {alert['text']}", "warning")
        for alert, on in [(a, False) for a in gone] + [(a, True) for a in tell]:
            for cb in list(self.listeners):
                try:
                    cb(alert, on)
                except Exception:  # noqa: BLE001
                    pass

    def _problems(self, now: float):
        """Yields (alert, seconds it must last before it matters, don't start warning about it right now)."""
        phones = [dict(d) for d in self.core.db.query("SELECT * FROM devices ORDER BY paired_at")]
        if not phones:
            return
        awake = now - self._awake_since
        yield from self._phones(phones, now, awake < PHONE_GRACE)
        yield from self._drives(awake < DRIVE_GRACE)

    def days(self) -> float:
        """After how many days without a backup (or without the mirror drive) to warn.  0 = never."""
        try:
            return max(0.0, float(self.core.config.get("warn_after_days", 7)))
        except (TypeError, ValueError):
            return 7.0

    def _phones(self, phones: list[dict], now: float, wait: bool):
        limit = self.days() * DAY
        for d in phones:
            idle = now - max(d["last_backup_ok"] or 0, d["paired_at"])
            if not limit or idle < limit:
                continue
            tried = d["last_backup_finished"] or 0
            if now - tried < limit and d["last_backup_status"] not in (None, "ok"):
                why = f"It tries, but doesn't finish. Last time: {d['last_backup_status'].removeprefix('error: ')}"
            elif now - (d["last_seen"] or 0) < min(limit, 2 * DAY):
                why = "It does connect to this PC. Open Proto-link on the phone and check that automatic backup is on."
            else:
                why = f"This PC hasn't seen it for {_days(now - (d['last_seen'] or d['paired_at']))}. " \
                      "Open Proto-link on the phone while it's on your home Wi-Fi."
            session = self.core.active_sessions.get(d["id"])
            busy = bool(session) and now - session.get("touched", session["started"]) < 600
            yield ({"id": f"phone:{d['id']}", "level": "warning", "page": "phones", "text": why,
                    "title": f"{d['name']} hasn't completed a backup for {_days(idle)}" if d["last_backup_ok"] else
                             f"{d['name']} has never completed a backup"}, 0, wait or busy)

    def _drives(self, wait: bool):
        def alert(id_, level, title, text):
            return {"id": id_, "level": level, "page": "storage", "title": title, "text": text}

        core = self.core
        if core.vault.status()["locked"]:
            yield alert("locked", "error", "Backups can't be saved: the encrypted backup is locked" if core.vault.on else
                        "Some backed-up files are encrypted and can't be opened",
                        "This PC doesn't have the key. Enter the password of the backup under Storage."), 0, False
        drives, mirror_id = core.storage.all_status(), core.config.get("mirror_location")
        if not drives:
            yield alert("no-drive", "error", "No backup drive is set up",
                        "Phones can't back up until you add a drive or folder under Storage."), 0, wait
            return
        mirror = next((s for s in drives if s["id"] == mirror_id), None) if len(drives) > 1 else None
        drives = [s for s in drives if s is not mirror]
        online = [s for s in drives if s["online"]]
        if not online:
            yield alert("offline", "error", "Backups can't be saved: no backup drive is connected",
                        f"Connect {_names([s['label'] for s in drives])}. {drives[0]['reason']}"), 0, wait
        for s in drives:
            if not s["online"]:
                yield alert(f"drive:{s['id']}", "warning", f"Backup drive “{s['label']}” isn't connected",
                            f"{s['reason']}. New files go to another drive, but the ones on this drive can't be checked."
                            .replace("?.", "?")), DAY, wait or not online
        reserve = float(core.config.get("min_free_gb", 5)) * GB
        if online:
            disks = {}  # two folders on one drive share its space
            for s in online:
                try:
                    disks[os.stat(s["path"]).st_dev] = s
                except OSError:
                    pass
            room = sum(max(0, s["free"] - reserve) for s in disks.values())
            if room < FULL:
                yield alert("full", "error", "Backups can't be saved: the backup drives are full",
                            "Make room, add another drive, or lower “Keep free on each drive” under Storage."), 0, wait
            elif room < min(LOW, sum(s["total"] for s in disks.values()) * 0.05):
                yield alert("low", "warning", "The backup drives are almost full",
                            f"There is room for another {room / GB:.1f} GB. Add another drive soon."), 0, wait
        if mirror:
            yield from self._mirror(mirror, alert, wait)

    def _mirror(self, mirror: dict, alert, wait: bool):
        core, limit = self.core, self.days() * DAY
        name, status = f"Mirror drive “{mirror['label']}”", core.mirror.status
        n = core.db.one("SELECT COUNT(*) AS n FROM files WHERE mirrored <> 1 AND problem IS NULL")["n"]
        waiting = f"{_files(n)} {'has' if n == 1 else 'have'} no second copy yet." if n else "New files get no second copy."
        if not mirror["online"]:
            if limit:  # some people connect their mirror only once a week
                yield alert("mirror", "warning", f"{name} hasn't been connected for {_days(limit)} or more",
                            f"{waiting} {mirror['reason']}"), limit, wait
        elif status["full"] and n:
            yield alert("mirror-full", "warning", f"{name} is full", f"{waiting} Use a larger mirror drive or make room."), \
                0, wait
        elif status["failed"]:
            yield alert("mirror-failed", "warning", f"{name} doesn't take all files",
                        f"{_files(status['failed'])} couldn't be copied. Last error: {status['last_error']}"), DAY, wait
