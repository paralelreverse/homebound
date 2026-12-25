"""Checks that everything that was backed up is still on the drives, unchanged.

A backup that nobody looks at can rot: a file is deleted by accident, a sector goes bad, a drive is
replaced by an incomplete copy.  Two checks run in the background:

* quick: is every file there, with the right size?  At every backup (for that phone) and once a day.
* full:  is the content still what the phone sent (SHA-256)?  Every file once in `check_every_days`, slowly,
  and never while a phone is backing up.

A bad file is repaired from another copy on the drives (mirror, duplicate) when there is one.  Otherwise it is
marked in the index, and the phone sends it again at its next backup.  Nothing is ever deleted: a damaged file
is moved to the ".damaged" folder next to the backup.
"""

from __future__ import annotations

import errno
import hashlib
import os
import threading
import time
from pathlib import Path

from .crypt import Locked, disk_size, is_sealed
from .storage import StorageError

DAY = 86400
CHUNK = 4 << 20
RESUME = 600        # a phone that continues an interrupted download within 10 minutes needs no new check

# SQL: the phone should still have the file (it wasn't deleted there, or replaced by the small copy of a video)
ON_PHONE = ("f.deleted_on_device=0 AND NOT EXISTS (SELECT 1 FROM transcodes t WHERE t.device_id=f.device_id "
            "AND t.orig_sha256=f.sha256 AND t.state='delivered')")


def sha256_from_disk(path: Path, go_on=lambda: True, gently: bool = False,
                     opener=lambda path: open(path, "rb", buffering=0)) -> str | None:
    """SHA-256 of what is really on the drive: Linux is asked to forget its copy in memory first.
    None if go_on() said stop.  gently: read only half of the time, so the drive stays usable.
    opener: Vault.open, for the content of a file that may be encrypted."""
    h = hashlib.sha256()
    with opener(path) as f:
        def forget():
            if hasattr(os, "posix_fadvise"):
                try:
                    os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                except OSError:
                    pass
        forget()
        while True:
            if not go_on():
                return None
            t = time.monotonic()
            b = f.read(CHUNK)
            if not b:
                forget()  # don't push other programs' files out of memory
                return h.hexdigest()
            h.update(b)
            if gently:
                time.sleep(min(1.0, time.monotonic() - t))


def _names(names: list[str]) -> str:
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _files(n: int) -> str:
    return "1 file" if n == 1 else f"{n:,} files"


class Checker(threading.Thread):
    def __init__(self, core):
        super().__init__(name="homebound-checker", daemon=True)
        self.core = core
        self.wake = threading.Event()
        self.stopping = False
        self.running = ""                       # "", "quick" or "full"
        self._guard = threading.Lock()
        self._quick_wanted: set[str] = set()    # device ids
        self._quick_running: str | None = None  # device id, or "*" for all
        self._last_quick = time.time() - DAY + 300  # first round 5 minutes after the start
        self._force_since = 0.0                 # "Check now": everything not checked since then
        self._found: dict[tuple, list[str]] = {}
        self._released: dict[tuple, float] = {}  # (device, original's sha) -> until when it counts as just checked

    # ------------------------------------------------------------- public
    def stop(self):
        self.stopping = True
        self.wake.set()

    def phone_connected(self, device_id: str) -> None:
        with self._guard:
            self._quick_wanted.add(device_id)
        self.wake.set()

    def check_now(self) -> None:
        self._force_since = time.time()
        self._last_quick = 0
        self.wake.set()

    def is_checking(self, device_id: str) -> bool:
        """True while a quick check of this phone's files is due or running."""
        with self._guard:
            return self.is_alive() and (device_id in self._quick_wanted or self._quick_running in (device_id, "*"))

    def status(self) -> dict:
        db, days = self.core.db, self._days()
        cutoff = max(time.time() - (days or 30) * DAY, self._force_since)
        r = db.one("SELECT COUNT(*) AS n, COALESCE(SUM(checked_at >= ? AND problem IS NULL),0) AS ok, "
                   "COALESCE(SUM(problem IS NOT NULL),0) AS bad FROM files", (cutoff,))
        resend = db.one(f"SELECT COUNT(*) AS n FROM files f WHERE problem IS NOT NULL AND {ON_PHONE}")["n"] \
            if r["bad"] else 0
        return {"files": r["n"], "checked": r["ok"], "bad": r["bad"], "resend": resend, "lost": r["bad"] - resend,
                "days": days, "running": self.running, "forced": bool(self._force_since)}

    def summary(self) -> str:
        """One or two sentences for the desktop app and the admin page."""
        s = self.status()
        if not s["files"]:
            return "Nothing is backed up yet"
        out = []
        if s["bad"]:
            out.append(f"{_files(s['bad'])} missing or damaged" + (f", {s['resend']:,} will be sent again by the phone"
                                                                    if s["resend"] else "")
                       + (f", {s['lost']:,} can't be recovered (see Activity)" if s["lost"] else "") + ".")
        if s["forced"] or (s["running"] == "full" and s["checked"] + s["bad"] < s["files"]):
            out.append(f"Checking… {s['checked']:,} of {s['files']:,} files")
        elif s["checked"] + s["bad"] >= s["files"]:
            out.append("All " * (not s["bad"]) + f"{_files(s['checked'])} checked in the last {s['days'] or 30:.0f} days")
        else:
            out.append(f"{s['checked']:,} of {_files(s['files'])} checked in the last {s['days'] or 30:.0f} days")
        return " ".join(out)

    def state(self, row, full: bool, go_on=lambda: True, gently: bool = False) -> str | None:
        """"" = fine, "missing", "damaged", or None = can't tell now (drive not connected, stopped)."""
        storage = self.core.storage
        try:
            path = storage.abs_path(row["location_id"], row["rel_path"])
        except StorageError:
            return None
        try:
            result = "" if path.stat().st_size == disk_size(path, row["size"]) else "damaged"
            if full and not result:
                digest = sha256_from_disk(path, go_on, gently, self.core.vault.open)
                if digest is None:
                    return None
                result = "" if digest == row["sha256"] else "damaged"
        except Locked:  # nothing is wrong with the file: the key is missing
            return None
        except (FileNotFoundError, NotADirectoryError):
            result = "missing"
        except OSError as e:
            if e.errno != errno.EIO:  # EIO: the drive can't read it.  Others say nothing about the file.
                return None
            result = "damaged"
        if result:
            try:  # a drive that was unplugged this moment looks like a missing file
                storage.root(row["location_id"])
            except StorageError:
                return None
        return result

    def confirm(self, row, full: bool) -> str | None:
        """Look at one file again while nothing else can change it, repair or mark it, and return its state."""
        core = self.core
        with core._lock_for(core._device_locks, row["device_id"]):
            now_row = core.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (row["device_id"], row["path"]))
            if not now_row or (now_row["sha256"], now_row["rel_path"], now_row["location_id"]) != \
                    (row["sha256"], row["rel_path"], row["location_id"]):
                return None  # replaced by a newer version meanwhile
            row = now_row
            was = row["problem"]
            state = self.state(row, full or bool(was), lambda: not self.stopping)
            if state is None:
                return None
            if state and self._repair(row):
                self._note(row, "repaired")
                return ""
            now = time.time()
            if state:
                core.db.execute("UPDATE files SET problem=?, checked_at=? WHERE device_id=? AND path=?",
                                (state, now, row["device_id"], row["path"]))
                if not was:
                    self._note(row, "resend" if self.on_phone(row) else "lost")
            elif full or was:
                self._mark_good(row)
                if was:
                    self._note(row, "back")
            return state

    def on_phone(self, row) -> bool:
        """Does the phone still have this exact file, as far as the PC knows?"""
        return bool(self.core.db.one(f"SELECT 1 FROM files f WHERE device_id=? AND path=? AND {ON_PHONE}",
                                     (row["device_id"], row["path"])))

    def release_original(self, device_id: str, sha: str) -> bool:
        """The phone asks for the small copy, to replace its original with it: read ours now, however recently
        it was checked.  This is the last moment to notice that it went bad."""
        now, key = time.time(), (device_id, sha)
        self._released = {k: until for k, until in self._released.items() if until > now}
        if key not in self._released:
            if not self.original_is_safe(device_id, sha):
                return False
            # When reading took so long that the phone gave up waiting, it finds the answer ready next time.
            self._released[key] = time.time() + (DAY if time.time() - now > 200 else RESUME)
        return True

    def original_is_safe(self, device_id: str, sha: str) -> bool:
        """Read the original of a video back from the drive: is it still what the phone sent?"""
        row = self.core.db.one("SELECT * FROM files WHERE device_id=? AND sha256=? "
                               "ORDER BY problem IS NOT NULL, verified_at DESC LIMIT 1", (device_id, sha))
        if not row:
            return False
        if not row["problem"]:
            if self.state(row, full=True, go_on=lambda: not self.stopping) == "":
                self._mark_good(row)
                return True
        state = self.confirm(row, full=True)
        self._report()
        return state == ""

    def _mark_good(self, row) -> None:
        now = time.time()
        self.core.db.execute(
            "UPDATE files SET problem=NULL, checked_at=?, verified_at=? WHERE device_id=? AND path=? AND sha256=? "
            "AND location_id=? AND rel_path=?",
            (now, now, row["device_id"], row["path"], row["sha256"], row["location_id"], row["rel_path"]))

    def find_copy(self, row, full: bool) -> Path | None:
        """Another copy of a file whose main copy can't be used.  full: read it completely first."""
        for p in self.copies(row):
            try:
                if p.stat().st_size == disk_size(p, row["size"]) and \
                        (not full or sha256_from_disk(p, opener=self.core.vault.open) == row["sha256"]):
                    return p
            except (OSError, Locked):
                continue
        return None

    def set_aside(self, row) -> None:
        """Move a damaged file out of the way.  It is kept: it may still be partly usable, or it was changed on purpose."""
        try:
            root = self.core.storage.root(row["location_id"])
            src = root / row["rel_path"]
            if not src.exists():
                return
            stem, ext = os.path.splitext(row["rel_path"])
            device_part, _, rest = stem.partition("/")
            stamp = time.strftime("%Y-%m-%d %H-%M-%S")
            dst, i = root / f"{device_part}/.damaged/{rest} ({stamp}){ext}", 2
            while dst.exists():
                dst, i = root / f"{device_part}/.damaged/{rest} ({stamp} {i}){ext}", i + 1
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)
        except (OSError, StorageError):
            pass  # the new copy then gets another name

    # ------------------------------------------------------------- repair
    def copies(self, row):
        """Other places on the drives that should hold the same content, the mirror drive first.  All drives are
        looked at, not only the current mirror: after a drive died, the mirror may have become a normal drive."""
        core = self.core
        mirror = core.config.get("mirror_location")
        places = [(l["id"], row["rel_path"]) for l in sorted(core.storage.locations(), key=lambda l: l["id"] != mirror)]
        for table in ("files", "versions"):
            places += [(r["location_id"], r["rel_path"]) for r in
                       core.db.query(f"SELECT location_id, rel_path FROM {table} WHERE sha256=? LIMIT 20", (row["sha256"],))]
        for loc, rel in places:
            if (loc, rel) != (row["location_id"], row["rel_path"]):
                try:
                    yield core.storage.abs_path(loc, rel)
                except StorageError:
                    continue

    def _repair(self, row) -> bool:
        core = self.core
        try:
            final = core.storage.abs_path(row["location_id"], row["rel_path"])
        except StorageError:
            return False
        tmp = final.with_name(f".{row['sha256'][:16]}.homebound-tmp")
        for src in self.copies(row):
            try:
                if src.stat().st_size != disk_size(src, row["size"]) or (final.exists() and os.path.samefile(src, final)):
                    continue
                if core.storage.status(core.storage.location(row["location_id"]))["free"] < row["size"] + (64 << 20):
                    return False
                tmp.parent.mkdir(parents=True, exist_ok=True)
                meta = core.details_of(row) if is_sealed(final) else None
                if core.vault.copy(src, tmp, row["size"], meta, lambda: not self.stopping) != row["sha256"]:
                    tmp.unlink()
                    continue
                self.set_aside(row)
                os.replace(tmp, final)
                os.utime(final, (row["mtime"], row["mtime"]))
            except (OSError, Locked):
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            now = time.time()
            core.db.execute("UPDATE files SET problem=NULL, checked_at=?, verified_at=0 WHERE device_id=? AND path=?",
                            (now, row["device_id"], row["path"]))
            return True
        return False

    # ------------------------------------------------------------- reports
    def _note(self, row, what: str) -> None:
        with self._guard:
            self._found.setdefault((row["device_id"], what), []).append(row["path"].rsplit("/", 1)[-1])

    def _report(self) -> None:
        with self._guard:
            found, self._found = self._found, {}
        for (dev, what), names in found.items():
            n, bad = _files(len(names)), "missing or damaged on this PC's drives"
            text, level = {
                "repaired": (f"Backup check: {n} missing or damaged, repaired from another copy", "warning"),
                "resend": (f"Backup check: {n} {bad}, to be sent again at the phone's next backup", "warning"),
                "lost": (f"Backup check: {n} {bad}, and no longer on the phone", "error"),
                "back": (f"Backup check: {n} back in order", "info"),
            }[what]
            self.core.events.log(f"{text}: {_names(names)}", level, dev)

    # ------------------------------------------------------------- work
    def _days(self) -> float:
        try:
            return max(0.0, float(self.core.config.get("check_every_days", 30)))
        except (TypeError, ValueError):
            return 30.0

    def _busy(self) -> bool:
        """A phone is backing up right now (sessions of phones that left without a goodbye don't count)."""
        now = time.time()
        return any(now - s.get("touched", s["started"]) < 120 for s in list(self.core.active_sessions.values()))

    def _go_on(self) -> bool:
        while self._busy() and not self.stopping and not self._quick_due():
            time.sleep(0.5)
        return not self.stopping and not self._quick_due()

    def _quick_due(self) -> bool:
        with self._guard:
            return bool(self._quick_wanted) or time.time() - self._last_quick > DAY

    def run(self):
        while not self.stopping:
            self.wake.clear()
            try:
                more = self._step()
            except Exception as e:  # noqa: BLE001 - one bad file must not end the checks
                if not self.stopping:
                    self.core.events.log(f"Backup check stopped early: {e}", "warning")
                more = False
            finally:
                self.running = ""
                with self._guard:
                    self._quick_running = None
            if not self.stopping:
                self._report()
            if not more:
                self.wake.wait(60)

    def _step(self) -> bool:
        with self._guard:
            wanted = next(iter(self._quick_wanted), None)
            if time.time() - self._last_quick > DAY:
                wanted, self._last_quick = "*", time.time()
                self._quick_wanted.clear()
            elif wanted:
                self._quick_wanted.discard(wanted)
            self._quick_running = wanted
        if wanted:
            self.running = "quick"
            self._quick(None if wanted == "*" else wanted)
            return True
        return self._full()

    def _online(self) -> list[str]:
        return [l["id"] for l in self.core.storage.all_status() if l["online"]]

    def _quick(self, device_id: str | None) -> None:
        core, last, mirror_stale = self.core, 0, False
        roots = {l["id"]: Path(l["path"]) for l in core.storage.all_status() if l["online"]}
        mirror = core.config.get("mirror_location")
        while not self.stopping:
            rows = core.db.query("SELECT rowid AS rid, * FROM files WHERE rowid > ? AND (? IS NULL OR device_id=?) "
                                 "ORDER BY rowid LIMIT 500", (last, device_id, device_id))
            if not rows:
                break
            last = rows[-1]["rid"]
            for r in rows:
                if self.stopping:
                    return
                # Files known to be damaged: once a day is enough to see whether a good copy turned up.
                if r["location_id"] in roots and (r["problem"] != "damaged" or not device_id):
                    if r["problem"] or not self._there(roots[r["location_id"]], r):
                        self.confirm(r, full=False)
                if r["mirrored"] == 1 and mirror in roots and r["location_id"] != mirror and not self._there(roots[mirror], r):
                    mirror_stale |= self._mirror_again(r, mirror)
        if mirror_stale:
            core.mirror.wake.set()

    @staticmethod
    def _there(root: Path, row) -> bool:
        try:
            return (root / row["rel_path"]).stat().st_size == disk_size(row["rel_path"], row["size"])
        except OSError:
            return False

    def _mirror_again(self, row, mirror: str) -> bool:
        try:  # still connected?
            self.core.storage.root(mirror)
        except StorageError:
            return False
        self.core.db.execute("UPDATE files SET mirrored=0 WHERE device_id=? AND path=? AND sha256=?",
                             (row["device_id"], row["path"], row["sha256"]))
        return True

    def _full(self) -> bool:
        """Read the files that weren't checked for the longest time.  True if there may be more to do."""
        core, days, forced = self.core, self._days(), self._force_since
        if not days and not forced:
            return False
        online = self._online()
        cutoff = max(forced, time.time() - days * DAY if days else 0)
        rows = core.db.query(
            f"SELECT * FROM files WHERE checked_at < ? AND location_id IN ({','.join('?' * len(online))}) "
            "ORDER BY checked_at LIMIT 50", (cutoff, *online))
        if not rows:
            if forced and forced == self._force_since:
                self._force_since = 0.0
                s = self.status()
                core.events.log(f"Backup check finished: {s['bad'] or 'no'} problem{'' if s['bad'] == 1 else 's'} "
                                f"in {_files(s['files'])}", "warning" if s["bad"] else "info")
            return False
        self.running = "full"
        mirror = core.config.get("mirror_location")
        for r in rows:
            state = self.state(r, True, self._go_on, gently=not forced)
            if not self._go_on():
                return True
            if state == "" and not r["problem"]:
                self._mark_good(r)
            elif state is None or self.confirm(r, full=True) is None:
                if r["location_id"] in self._online():  # unreadable for another reason: don't get stuck on it
                    core.db.execute("UPDATE files SET checked_at=? WHERE device_id=? AND path=? AND sha256=?",
                                    (time.time(), r["device_id"], r["path"], r["sha256"]))
                continue
            if state == "" and r["mirrored"] == 1 and mirror in online and r["location_id"] != mirror:
                self._check_mirror(r, mirror, gently=not forced)
        return True

    def _check_mirror(self, row, mirror: str, gently: bool) -> None:
        try:
            digest = sha256_from_disk(self.core.storage.abs_path(mirror, row["rel_path"]), self._go_on, gently,
                                      self.core.vault.open)
        except StorageError:
            return
        except OSError:
            digest = "unreadable"
        if digest is not None and digest != row["sha256"] and self._mirror_again(row, mirror):
            self.core.mirror.wake.set()

