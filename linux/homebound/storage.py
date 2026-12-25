"""Backup locations (one or more drives), path mapping and mirroring."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path, PurePosixPath

from . import CATEGORIES

MARKER = ".homebound-location"
SEALED = ".protolink"  # encrypted files end like this, and no others (see crypt.py)
GB = 1_000_000_000


class StorageError(Exception):
    pass


class StorageFull(StorageError):
    pass


# Characters that are invalid on NTFS/exFAT/FAT drives (commonly used for
# external HDDs).  Replacing them keeps the backup portable between systems.
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_component(part: str) -> str:
    part = _BAD_CHARS.sub("_", part).rstrip(" .")
    if part in ("", ".", ".."):
        part = "_"
    raw = part.encode("utf-8")
    if len(raw) > 240:  # leave room for version suffixes
        stem, dot, ext = part.rpartition(".")
        if not dot or len(ext) > 16:
            stem, ext = part, ""
        keep = 240 - len(ext.encode()) - 1
        stem = stem.encode("utf-8")[:keep].decode("utf-8", "ignore")
        part = f"{stem}.{ext}" if ext else stem
    return part


def phone_path_parts(phone_path: str) -> list[str]:
    """Split and validate a path sent by the phone, e.g. 'primary/DCIM/Camera/a.mp4'."""
    if not phone_path or "\x00" in phone_path or len(phone_path) > 4096:
        raise StorageError("invalid path")
    parts = [p for p in PurePosixPath(phone_path).parts if p not in ("", "/", ".")]
    if not parts or any(p == ".." for p in parts):
        raise StorageError("invalid path")
    return parts


def device_relative_path(device_folder: str, category: str, phone_path: str, snapshot_ts: float | None = None) -> str:
    """Map a phone path to a path relative to a location root.

    primary/DCIM/Camera/VID_1.mp4  ->  <Device>/Videos/DCIM/Camera/VID_1.mp4
    sd-1234-ABCD/Music/a.mp3       ->  <Device>/Music/SD card 1234-ABCD/Music/a.mp3
    exports/sms.xml (snapshot)     ->  <Device>/Messages/sms 2026-12-10 18-30-00.xml
    """
    parts = phone_path_parts(phone_path)
    if parts[0] == "primary":
        parts = parts[1:]
    elif parts[0].startswith("sd-"):
        parts[0] = "SD card " + parts[0][3:]
    elif parts[0] in ("exports", "apps"):
        parts = parts[1:]
    if not parts:
        raise StorageError("invalid path")
    if snapshot_ts is not None:
        name = parts[-1]
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        stamp = time.strftime("%Y-%m-%d %H-%M-%S", time.localtime(snapshot_ts))
        parts[-1] = f"{stem} {stamp}" + (f".{ext}" if ext else "")
    if parts[-1].endswith(SEALED):
        parts[-1] += "_"
    folder = CATEGORIES.get(category, ("", "Files"))[1]
    return "/".join([safe_component(device_folder), folder] + [safe_component(p) for p in parts])


class Storage:
    def __init__(self, config, events):
        self.config = config
        self.events = events

    # ------------------------------------------------------------ locations
    def locations(self) -> list[dict]:
        return self.config.get("locations", [])

    def location(self, loc_id: str) -> dict | None:
        for loc in self.locations():
            if loc["id"] == loc_id:
                return loc
        return None

    def status(self, loc: dict) -> dict:
        root = Path(loc["path"])
        st = {"id": loc["id"], "label": loc.get("label") or root.name, "path": str(root),
              "online": False, "reason": "", "free": 0, "total": 0}
        if not root.is_dir():
            st["reason"] = "Folder not found - is the drive connected and mounted?"
            return st
        try:
            marker = json.loads((root / MARKER).read_text())
        except (OSError, ValueError):
            st["reason"] = "Drive not mounted (location marker file is missing)"
            return st
        if marker.get("id") != loc["id"]:
            st["reason"] = "A different backup drive is mounted here"
            return st
        try:
            usage = shutil.disk_usage(root)
        except OSError as e:
            st["reason"] = str(e)
            return st
        st["free"], st["total"] = usage.free, usage.total
        if not os.access(root, os.W_OK):
            st["reason"] = "Not writable"
            return st
        st["online"] = True
        return st

    def all_status(self) -> list[dict]:
        return [self.status(loc) for loc in self.locations()]

    def add_location(self, path: str, label: str | None = None) -> dict:
        root = Path(path).expanduser()
        if not root.is_dir():
            raise StorageError(f"{root} is not a folder")
        if not os.access(root, os.W_OK):
            raise StorageError(f"{root} is not writable")
        if str(root).startswith("/run/user/") and "/doc/" in str(root):
            raise StorageError(
                "This folder was shared through the Flatpak document portal, which is too slow "
                "for backups.  Give Proto-link direct access instead, e.g.:\n"
                f"  flatpak override --user --filesystem={path} io.github.homebound.Homebound")
        resolved = str(root.resolve())
        for loc in self.locations():
            if str(Path(loc["path"]).resolve()) == resolved:
                raise StorageError("This folder is already a backup location")
        marker_file = root / MARKER
        loc_id = None
        try:
            loc_id = json.loads(marker_file.read_text()).get("id")
        except (OSError, ValueError):
            pass
        loc_id = loc_id or secrets.token_hex(6)
        marker_file.write_text(json.dumps({
            "id": loc_id,
            "server_id": self.config.get("server_id"),
            "note": "Proto-link backup location. Do not delete this file - it is used to detect "
                    "whether this drive is mounted.",
        }, indent=2))
        loc = {"id": loc_id, "label": label or root.name or resolved, "path": resolved}
        self.config.update(lambda d: d["locations"].append(loc))
        self.events.log(f"Added backup location {loc['label']} ({resolved})")
        return loc

    def remove_location(self, loc_id: str) -> None:
        def fn(d):
            d["locations"] = [l for l in d["locations"] if l["id"] != loc_id]
            d["category_locations"] = {k: v for k, v in d["category_locations"].items() if v != loc_id}
            if d.get("mirror_location") == loc_id:
                d["mirror_location"] = None
        self.config.update(fn)

    def root(self, loc_id: str) -> Path:
        loc = self.location(loc_id)
        if not loc:
            raise StorageError("unknown backup location")
        st = self.status(loc)
        if not st["online"]:
            raise StorageError(f"Backup location '{st['label']}' is offline: {st['reason']}")
        return Path(loc["path"])

    def abs_path(self, loc_id: str, rel: str) -> Path:
        return self.root(loc_id) / rel

    def choose(self, category: str, size: int) -> str:
        """Pick a location for a new file: the one assigned to the category if
        it is online and has room, otherwise the first other location that has."""
        locs = self.locations()
        if not locs:
            raise StorageError("No backup location configured. Add a folder/drive in Proto-link > Storage.")
        reserve = int(float(self.config.get("min_free_gb", 5)) * GB)
        preferred = self.config.location_for_category(category)
        ordered = sorted(locs, key=lambda l: 0 if l["id"] == preferred else 1)
        mirror = self.config.get("mirror_location")
        reasons = []
        for loc in ordered:
            if loc["id"] == mirror and len(locs) > 1:
                continue  # the mirror drive only receives copies
            st = self.status(loc)
            if not st["online"]:
                reasons.append(f"{st['label']}: {st['reason']}")
                continue
            if st["free"] - size < reserve:
                reasons.append(f"{st['label']}: full")
                continue
            return loc["id"]
        raise StorageFull("No backup location has room for this file. " + "; ".join(reasons))


class Mirror(threading.Thread):
    """Copies every backed-up file to the optional mirror drive."""

    def __init__(self, core):
        super().__init__(name="homebound-mirror", daemon=True)
        self.core = core
        self.wake = threading.Event()
        self.stopping = False
        self.status = {"pending": 0, "last_error": "", "full": False, "failed": 0}

    def stop(self):
        self.stopping = True
        self.wake.set()

    def run(self):
        while not self.stopping:
            self.wake.wait(600)
            self.wake.clear()
            try:
                self._pass()
            except Exception as e:  # noqa: BLE001
                self.status["last_error"] = str(e)

    def _pass(self):
        core = self.core
        mirror_id = core.config.get("mirror_location")
        if not mirror_id:
            return
        try:
            mroot = core.storage.root(mirror_id)
        except StorageError as e:
            self.status["last_error"] = str(e)
            return
        reserve = int(float(core.config.get("min_free_gb", 5)) * GB)  # same limit as the other drives
        while not self.stopping:
            rows = core.db.query(
                "SELECT device_id, path, location_id, rel_path, sha256, size FROM files "
                "WHERE mirrored = 0 AND problem IS NULL LIMIT 200")
            self.status["pending"] = core.db.one("SELECT COUNT(*) AS n FROM files WHERE mirrored = 0 "
                                                 "AND problem IS NULL")["n"]
            if not rows:
                self._finished()
                return
            for r in rows:
                if self.stopping:
                    return
                if r["location_id"] == mirror_id:
                    self._mark(r)
                    continue
                try:
                    src = core.storage.abs_path(r["location_id"], r["rel_path"])
                    dst = mroot / r["rel_path"]
                    if r["rel_path"].endswith(SEALED):
                        core.vault.put_on(mirror_id, mroot)
                    if shutil.disk_usage(mroot).free - r["size"] < reserve:
                        self.status.update(last_error="Mirror drive is full", full=True)
                        return
                    self.status["full"] = False
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(dst.name + ".homebound-tmp")
                    shutil.copy2(src, tmp)
                    os.replace(tmp, dst)
                    if not self._mark(r):
                        self._outdated(r, dst)
                except (OSError, StorageError) as e:
                    self.status["last_error"] = str(e)
                    # skip for now (source drive offline etc.), retry on the next pass
                    core.db.execute("UPDATE files SET mirrored = -1 WHERE device_id=? AND path=?",
                                    (r["device_id"], r["path"]))
            time.sleep(0)

    def _finished(self):
        """Everything was tried.  Files on a drive that isn't connected now aren't the mirror's fault."""
        core = self.core
        online = [s["id"] for s in core.storage.all_status() if s["online"]]
        self.status["full"] = False
        self.status["failed"] = core.db.one(
            "SELECT COUNT(*) AS n FROM files WHERE mirrored = -1 AND problem IS NULL "
            f"AND location_id IN ({','.join('?' * len(online))})", online)["n"]
        if not self.status["failed"]:
            self.status["last_error"] = ""

    def _mark(self, r) -> bool:
        return bool(self.core.db.execute(
            "UPDATE files SET mirrored = 1 WHERE device_id=? AND path=? AND sha256=? AND rel_path=?",
            (r["device_id"], r["path"], r["sha256"], r["rel_path"])).rowcount)

    def _outdated(self, r, dst: Path) -> None:
        """The file was encrypted while it was being copied: don't leave the readable copy on the mirror."""
        now = self.core.db.one("SELECT rel_path FROM files WHERE device_id=? AND path=?", (r["device_id"], r["path"]))
        if now and now["rel_path"].endswith(SEALED) != r["rel_path"].endswith(SEALED):
            dst.unlink(missing_ok=True)

    def requeue_failed(self):
        self.core.db.execute("UPDATE files SET mirrored = 0 WHERE mirrored = -1")
        self.wake.set()
