"""The backup service: everything except HTTP parsing and the GUI."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import threading
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from . import APP_NAME, CATEGORIES, PROTOCOL_VERSION, SNAPSHOT_CATEGORIES, VERSION
from .alerts import Alerts
from .certgen import ensure_certificate
from .check import Checker
from .config import ConfigStore, Paths
from .crypt import Damaged, Vault, disk_size, is_sealed, written
from .db import Database, EventLog
from .link import LinkManager, unique_path
from .seal import Sealer
from .storage import SEALED, Mirror, Storage, StorageError, device_relative_path, phone_path_parts, safe_component
from .transcode import Transcoder, sha256_file
from .updates import Updates

PAIRING_TTL = 600  # seconds a pairing QR code stays valid
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = "", **extra):
        super().__init__(message or code)
        self.status, self.code, self.message, self.extra = status, code, message or code, extra


def local_ipv4_addresses() -> list[str]:
    found: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent; picks the LAN interface
        found.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    try:  # Linux: every local address, also inside the Flatpak sandbox
        lines = Path("/proc/net/fib_trie").read_text().splitlines()
        for i, line in enumerate(lines):
            if "/32 host LOCAL" in line and i > 0:
                found.append(lines[i - 1].split()[-1])
    except OSError:
        pass
    out = []
    for ip in found:
        if ip.startswith(("127.", "169.254.", "0.")) or ip in out:
            continue
        out.append(ip)
    # private LAN ranges first
    out.sort(key=lambda ip: 0 if ip.startswith(("192.168.", "10.", "172.")) else 1)
    return out


class HomeboundCore:
    def __init__(self, home: Path | None = None):
        self.paths = Paths(home)
        self.config = ConfigStore(self.paths.config_file)
        self.db = Database(self.paths.db_file)
        self.events = EventLog(self.db)
        self.storage = Storage(self.config, self.events)
        self.cert_path, self.key_path, self.fingerprint = ensure_certificate(self.paths.tls_dir)
        self.sealer = Sealer(self)
        self.vault = Vault(self)
        self.transcoder = Transcoder(self)
        self.mirror = Mirror(self)
        self.checker = Checker(self)
        self.alerts = Alerts(self)
        self.config.listeners.append(lambda *_: setattr(self.alerts, "due", True))
        self.config.listeners.append(self._encryption_changed)
        self.updates = Updates(self)
        self.link = LinkManager(self)
        self.server_state = {"running": False, "error": "", "port": None}
        self._servers: list = []
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._upload_locks: dict[str, threading.Lock] = {}
        self._receiving: dict[str, socket.socket] = {}  # upload id -> the connection that is sending it
        self._device_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._hashers: dict[str, tuple] = {}   # upload id -> (sha256 object, bytes hashed)
        self._tails: dict[str, tuple] = {}     # upload id -> (bytes on the drive, encrypted later: too few for a piece)
        self.active_sessions: dict[str, dict] = {}
        self._other_copy_noted: dict[tuple, float] = {}
        self._browse_noted: dict[tuple, float] = {}
        self._save_lock = threading.Lock()

    # ================================================================ lifecycle
    def start(self) -> None:
        from .server import DiscoveryResponder, start_https_server
        port = int(self.config.get("port"))
        try:
            srv = start_https_server(self, port)
            self._servers.append(srv)
            self.server_state.update(running=True, error="", port=port)
            self.events.log(f"Listening on port {port} ({', '.join(local_ipv4_addresses()) or 'no network'})")
        except OSError as e:
            self.server_state.update(running=False, error=f"Cannot listen on port {port}: {e}", port=port)
            self.events.log(self.server_state["error"], "error")
        try:
            disc = DiscoveryResponder(self, int(self.config.get("discovery_port")))
            disc.start()
            self._threads.append(disc)
        except OSError as e:
            self.events.log(f"LAN discovery unavailable: {e}", "warning")
        self.start_admin()
        self.transcoder.start()
        self.mirror.start()
        self.mirror.wake.set()
        self.checker.start()
        self.sealer.start()
        hk = threading.Thread(target=self._housekeeping, name="homebound-housekeeping", daemon=True)
        hk.start()
        self._threads.append(hk)

    def start_admin(self) -> None:
        """The browser admin page, if it is enabled and has a password."""
        wa = self.config.get("web_admin") or {}
        if not wa.get("enabled") or getattr(self, "admin_server", None):
            return
        if not wa.get("password_hash"):
            self.events.log("Admin page not started: set a password first (homebound set-password)", "warning")
            return
        from .web import start_admin_server
        try:
            self.admin_server = start_admin_server(self, int(wa.get("port", 47802)))
            self._servers.append(self.admin_server)
            ips = local_ipv4_addresses()
            self.events.log(f"Admin page: https://{ips[0] if ips else '<this-server>'}:{wa.get('port', 47802)}/")
        except OSError as e:
            self.events.log(f"Cannot start the admin page on port {wa.get('port')}: {e}", "error")

    def stop(self) -> None:
        self._stop.set()
        self.link.stop()
        for srv in self._servers:
            srv.shutdown()
            srv.server_close()
        for t in self._threads:
            if hasattr(t, "stop"):
                t.stop()
        self.transcoder.stop()
        self.mirror.stop()
        self.checker.stop()
        self.sealer.stop()
        self.server_state["running"] = False

    def _housekeeping(self) -> None:
        n = 0
        while not self._stop.wait(5):
            n += 1
            self.config.maybe_reload()
            self.vault.reload()
            if n % 12 == 1 or self.alerts.due:
                try:
                    self.alerts.look()
                except Exception as e:  # noqa: BLE001 - housekeeping must go on
                    print("looking for problems failed:", e)
            if n % 12 == 1 and self.link.enabled:  # not before the alpha notice was accepted
                self.updates.look()
            if n % 720 == 1:  # hourly
                now = time.time()
                self.db.execute("DELETE FROM pairing_tokens WHERE expires < ?", (now,))
                for up in self.db.query("SELECT * FROM uploads WHERE updated < ?", (now - 14 * 86400,)):
                    self._drop_upload(up)
                self.mirror.requeue_failed()
                self.vault.put_on_drives()

    # ================================================================== helpers
    def _lock_for(self, table: dict, key: str) -> threading.Lock:
        with self._locks_guard:
            if key not in table:
                table[key] = threading.Lock()
            return table[key]

    def _encryption_changed(self) -> None:
        """Encryption was turned on or off, or a drive was added."""
        self.vault.reload()
        self.sealer.forget_counts()
        if self.sealer.is_alive():
            self.sealer.wake.set()

    @staticmethod
    def details(rel: str, mtime: float, size: int, sha: str, saved: float, snapshot: bool) -> dict:
        """What an encrypted file says about itself, for getting it back without this PC (see crypt.export)."""
        return {"path": rel, "mtime": mtime, "size": size, "sha256": sha, "saved": saved,
                **({"snapshot": True} if snapshot else {})}

    def details_of(self, row) -> dict:
        """The same for a row of the files table."""
        snapshot = row["category"] in SNAPSHOT_CATEGORIES
        rel = device_relative_path(self.device_folder(row["device_id"]), row["category"], row["path"],
                                   row["backed_up_at"] if snapshot else None)
        return self.details(rel, row["mtime"], row["size"], row["sha256"], row["backed_up_at"], snapshot)

    def free_name(self, root: Path, rel: str, sealed: bool) -> str:
        """Where to store a file.  If something is there already, it is never overwritten: a number is added."""
        stem, ext = os.path.splitext(rel)
        i = 0
        while True:
            name = f"{stem}~{i}{ext}" if i else rel
            if sealed:
                name = self.vault.sealed_name(name)
            if not (root / name).exists():
                return name
            i += 1

    def device_folder(self, device_id: str) -> str:
        row = self.db.one("SELECT folder FROM devices WHERE id=?", (device_id,))
        if not row:
            raise ApiError(404, "unknown_device")
        return row["folder"]

    def hello(self) -> dict:
        return {"app": APP_NAME, "version": VERSION, "protocol": PROTOCOL_VERSION,
                "server_id": self.config.get("server_id"), "name": self.config.get("server_name"),
                "link": self.link.enabled}

    # ================================================================== pairing
    def create_pairing(self, restore: bool = False) -> dict:
        """A one-time pairing code.  restore=True also lets the new phone restore other phones'
        backups (for setting up a replacement phone)."""
        token = secrets.token_urlsafe(18)
        now = time.time()
        self.db.execute("INSERT INTO pairing_tokens(token_hash, created, expires, restore) VALUES (?,?,?,?)",
                        (hashlib.sha256(token.encode()).hexdigest(), now, now + PAIRING_TTL, 1 if restore else 0))
        addrs = local_ipv4_addresses()
        q = urllib.parse.urlencode({
            "v": PROTOCOL_VERSION,
            "id": self.config.get("server_id"),
            "n": self.config.get("server_name"),
            "h": ",".join(addrs),
            "p": self.config.get("port"),
            "dp": self.config.get("discovery_port"),
            "fp": self.fingerprint,
            "t": token,
        })
        return {"uri": f"homebound://pair?{q}", "token": token, "expires": now + PAIRING_TTL, "addresses": addrs}

    def pair(self, body: dict, ip: str) -> dict:
        token = str(body.get("token", ""))
        th = hashlib.sha256(token.encode()).hexdigest()
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM pairing_tokens WHERE token_hash=?", (th,)).fetchone()
            if not row or row["expires"] < time.time():
                raise ApiError(403, "invalid_token", "This pairing code is invalid or has expired. "
                                                     "Create a new one on the PC.")
            c.execute("DELETE FROM pairing_tokens WHERE token_hash=?", (th,))
            restore_access = int(row["restore"] or 0)
        name = str(body.get("device_name") or "Android phone")[:80]
        phone_key = self._phone_key(body)
        known = phone_key and self.db.one("SELECT * FROM devices WHERE phone_key=?", (phone_key,))
        if known:
            restore_access = restore_access or known["restore_access"]
        elif phone_key:
            known = self.db.bring_back_phone(phone_key)
        if known:
            return self._pair_again(known["id"], name, body, ip, restore_access)
        device_id = secrets.token_hex(8)
        key = secrets.token_urlsafe(32)
        base = safe_component(name)
        folder, i = base, 2
        while self.db.one("SELECT 1 FROM devices WHERE folder=? UNION SELECT 1 FROM unpaired_devices WHERE folder=?",
                          (folder, folder)):
            folder, i = f"{base} ({i})", i + 1
        self.db.execute(
            "INSERT INTO devices(id, name, model, os, folder, key_hash, paired_at, last_seen, last_ip, restore_access, "
            "phone_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (device_id, name, str(body.get("model", ""))[:80], str(body.get("os", ""))[:80], folder,
             hashlib.sha256(key.encode()).hexdigest(), time.time(), time.time(), ip, restore_access, phone_key))
        self.events.log(f"Paired new phone '{name}' from {ip}", device_id=device_id)
        return {"device_id": device_id, "device_key": key, "server_id": self.config.get("server_id"),
                "server_name": self.config.get("server_name"), "continued": False}

    @staticmethod
    def _phone_key(body: dict) -> str | None:
        phone_id = str(body.get("phone_id") or "")
        return hashlib.sha256(phone_id.encode()).hexdigest() if len(phone_id) >= 32 else None

    def _pair_again(self, device_id: str, name: str, body: dict, ip: str, restore_access: int) -> dict:
        """The app was reinstalled, or the phone was unpaired: go on with its backup, in the same folder."""
        key, now = secrets.token_urlsafe(32), time.time()
        self.db.execute("UPDATE devices SET name=?, model=?, os=?, key_hash=?, paired_at=?, last_seen=?, last_ip=?, "
                        "restore_access=? WHERE id=?",
                        (name, str(body.get("model", ""))[:80], str(body.get("os", ""))[:80],
                         hashlib.sha256(key.encode()).hexdigest(), now, now, ip, int(restore_access), device_id))
        self.active_sessions.pop(device_id, None)
        self.link.drop(device_id)  # the earlier key doesn't work any more
        self.events.log(f"Paired with '{name}' again from {ip}. Its backup continues", device_id=device_id)
        return {"device_id": device_id, "device_key": key, "server_id": self.config.get("server_id"),
                "server_name": self.config.get("server_name"), "continued": True}

    def authenticate(self, header: str | None, ip: str) -> dict:
        if not header or not header.startswith("Bearer "):
            raise ApiError(401, "unauthorized")
        device_id, _, key = header[7:].strip().partition(".")
        row = self.db.one("SELECT * FROM devices WHERE id=?", (device_id,))
        if not row or not hmac.compare_digest(row["key_hash"], hashlib.sha256(key.encode()).hexdigest()):
            raise ApiError(401, "unauthorized", "This phone is not paired with this PC (anymore).")
        self.db.execute("UPDATE devices SET last_seen=?, last_ip=? WHERE id=?", (time.time(), ip, device_id))
        return dict(row)

    def list_devices(self) -> list[dict]:
        out = []
        for d in self.db.query("SELECT * FROM devices ORDER BY paired_at"):
            d = dict(d)
            s = self.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS bytes, "
                            "COALESCE(SUM(deleted_on_device),0) AS deleted FROM files WHERE device_id=?", (d["id"],))
            d.update(files=s["n"], bytes=s["bytes"], deleted=s["deleted"])
            d["saved_on_phone"] = self.db.one(
                "SELECT COALESCE(SUM(orig_size - out_size),0) AS s FROM transcodes "
                "WHERE device_id=? AND state='delivered'", (d["id"],))["s"]
            s = self.active_sessions.get(d["id"])
            # A phone that left in the middle says no goodbye.  It waits up to half an hour for videos without a word.
            d["active"] = bool(s) and time.time() - s["touched"] < 40 * 60
            d["session"] = s if d["active"] else None
            d.pop("key_hash", None)
            d["recognisable"] = bool(d.pop("phone_key", None))  # its backup can continue after unpairing
            out.append(d)
        return out

    def set_restore_access(self, device_id: str, allowed: bool) -> None:
        row = self.db.one("SELECT name FROM devices WHERE id=?", (device_id,))
        if not row:
            raise ApiError(404, "unknown_device")
        self.db.execute("UPDATE devices SET restore_access=? WHERE id=?", (1 if allowed else 0, device_id))
        self.events.log(f"'{row['name']}' {'may now' if allowed else 'may no longer'} restore other phones' backups",
                        device_id=device_id)

    def remove_device(self, device_id: str) -> None:
        """Forget a phone.  Its backed-up files stay on the drives, and the list of them is set aside for when it
        is paired again."""
        name = self.db.one("SELECT name, phone_key FROM devices WHERE id=?", (device_id,))
        if name and name["phone_key"] and self.db.one("SELECT 1 FROM files WHERE device_id=?", (device_id,)):
            self.db.set_aside_phone(device_id)
        for table in ("files", "versions", "uploads", "transcodes"):
            self.db.execute(f"DELETE FROM {table} WHERE device_id=?", (device_id,))
        self.db.execute("DELETE FROM devices WHERE id=?", (device_id,))
        self.link.drop(device_id)
        if name:
            self.events.log(f"Unpaired '{name['name']}' (its backup files were kept)")

    # ================================================================= sessions
    def session_start(self, dev: dict, body: dict) -> dict:
        now = time.time()
        wants = 1 if body.get("replace_videos", True) else 0
        self.db.execute("UPDATE devices SET session_started=?, last_backup_started=?, wants_transcodes=? WHERE id=?",
                        (now, now, wants, dev["id"]))
        phone_key = self._phone_key(body)
        if phone_key and not dev["phone_key"]:  # paired with an app before 1.3: remember it from now on
            self.db.execute("UPDATE devices SET phone_key=? WHERE id=? AND NOT EXISTS (SELECT 1 FROM devices WHERE "
                            "phone_key=? UNION SELECT 1 FROM unpaired_devices WHERE phone_key=?)",
                            (phone_key, dev["id"], phone_key, phone_key))
        self.active_sessions[dev["id"]] = {"started": now, "touched": now, "files": 0, "bytes": 0, "current": ""}
        self.checker.phone_connected(dev["id"])
        if wants and self.config.transcode().get("enabled"):
            # Videos backed up while replacement was off get a job now (small ones are skipped quickly).
            self.db.execute(
                "INSERT OR IGNORE INTO transcodes(device_id, orig_sha256, path, state, orig_size, created, updated) "
                "SELECT device_id, sha256, path, 'queued', size, ?, ? FROM files "
                "WHERE device_id=? AND category='videos' AND deleted_on_device=0", (now, now, dev["id"]))
            self.transcoder.wake.set()
        self.events.log("Backup started (requested on the phone)" if body.get("manual")
                        else "Phone came home - backup started", device_id=dev["id"])
        locs = self.storage.all_status()
        return {"server": self.hello(), "warnings": self.alerts.for_phones(), "warn_after_days": self.alerts.days(),
                "latest_version": self.updates.for_phones(),
                "locations_online": sum(1 for l in locs if l["online"]),
                "locations": len(locs), "last_backup": dev.get("last_backup_finished"),
                "transcode_enabled": bool(self.config.transcode().get("enabled"))}

    def session_finish(self, dev: dict, body: dict) -> dict:
        stats = body.get("stats") or {}
        status = str(body.get("status") or "ok")[:200]
        self.db.execute("UPDATE devices SET last_backup_finished=?, last_backup_status=?, last_backup_stats=?, "
                        "last_backup_ok=CASE WHEN ?='ok' THEN ? ELSE last_backup_ok END WHERE id=?",
                        (time.time(), status, json.dumps(stats), status, time.time(), dev["id"]))
        self.alerts.due = True
        self.active_sessions.pop(dev["id"], None)
        up = stats.get("uploaded_files", 0)
        mb = stats.get("uploaded_bytes", 0) / 1e6
        self.events.log(f"Backup finished ({status}): {up} new files, {mb:.0f} MB", device_id=dev["id"])
        return {"ok": True}

    def _session_progress(self, device_id: str, current: str = "", add_bytes: int = 0, add_files: int = 0):
        s = self.active_sessions.get(device_id)
        if s is not None:
            s["current"] = current or s["current"]
            s["bytes"] += add_bytes
            s["files"] += add_files
            s["touched"] = time.time()

    # =================================================================== files
    def check_files(self, dev: dict, files: list) -> dict:
        if not isinstance(files, list) or len(files) > 2000:
            raise ApiError(400, "bad_request", "files must be a list of at most 2000 entries")
        now = time.time()
        results = []
        others = [d for d in self.restore_source_ids(dev) if d != dev["id"]]
        for f in files:
            path, sha = str(f.get("path", "")), str(f.get("sha256", "")).lower()
            category = str(f.get("category", "files"))
            try:
                phone_path_parts(path)
            except StorageError:
                results.append({"path": path, "status": "invalid"})
                continue
            status = "need"
            row = self.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (dev["id"], path))
            small = self.db.one("SELECT * FROM transcodes WHERE device_id=? AND out_sha256=? AND path=?",
                                (dev["id"], sha, path))
            if row and row["sha256"] == sha:
                if self._is_there(row):
                    status = "have"
            elif small:
                # The phone holds our downscaled copy; the original is backed up.  If the original got lost,
                # the small copy is the best that is left: take it, unless the PC still has it.
                if not row or self._is_there(row) or self._has_small_copy(small):
                    status = "have"
            elif category not in SNAPSHOT_CATEGORIES and not row:
                other = self.db.one("SELECT * FROM files WHERE device_id=? AND sha256=? AND problem IS NULL "
                                    "LIMIT 1", (dev["id"], sha))
                if not other and others:
                    # restored from another phone's backup: the PC already has these bytes
                    other = self.db.one(f"SELECT * FROM files WHERE device_id IN ({','.join('?' * len(others))}) "
                                        "AND sha256=? AND problem IS NULL LIMIT 1", (*others, sha))
                if other and self._link_duplicate(dev, dict(other), path, category, f):
                    status = "have"
                elif category == "videos" and others and self._link_restored_small_copy(dev, others, sha, path, f):
                    status = "have"
            if status == "have":
                self.db.execute("UPDATE files SET last_seen=?, deleted_on_device=0 WHERE device_id=? AND path=?",
                                (now, dev["id"], path))
            results.append({"path": path, "status": status})
        return {"results": results}

    def _is_there(self, row) -> bool:
        """False if a backed-up file is known to be bad or turns out to be gone.  (Drive not connected: assume it's fine.)"""
        if self._drive_removed(row):
            return False
        if not row["problem"] and not self.checker.state(row, full=False):
            return True
        return self.checker.confirm(row, full=False) in ("", None) and not self.db.one(
            "SELECT 1 FROM files WHERE device_id=? AND path=? AND problem IS NOT NULL", (row["device_id"], row["path"]))

    def _drive_removed(self, row) -> bool:
        """The user took the file's drive out of the list, and no other drive has a copy."""
        return not self.storage.location(row["location_id"]) and not self.checker.find_copy(row, full=False)

    def known_files(self, dev: dict, after: str = "", limit: int = 1000) -> dict:
        """One page of the files the PC believes to be on this phone.  After reinstalling, the app doesn't know what it
        had backed up, so it compares: what was deleted meanwhile shouldn't come back with a restore."""
        rows = self.db.query("SELECT path, category FROM files WHERE device_id=? AND deleted_on_device=0 AND path > ? "
                             "ORDER BY path LIMIT ?", (dev["id"], after, limit + 1))
        return {"items": [dict(r) for r in rows[:limit]], "next": rows[limit - 1]["path"] if len(rows) > limit else None}

    def _has_small_copy(self, job) -> bool:
        try:
            return bool(job["out_rel"]) and \
                self.storage.abs_path(job["location_id"], job["out_rel"]).stat().st_size == \
                disk_size(job["out_rel"], job["out_size"])
        except (OSError, StorageError):
            return False

    def lost_files(self, dev: dict, after: str = "", limit: int = 1000) -> dict:
        """One page of this phone's files that are missing or damaged on the PC, so it can send them again.
        checking: the quick check that starts with every backup isn't done yet; ask again."""
        checking = self.checker.is_checking(dev["id"])  # first, so nothing found meanwhile is missed
        rows = self.db.query("SELECT path, sha256 FROM files WHERE device_id=? AND problem IS NOT NULL "
                             "AND deleted_on_device=0 AND path > ? ORDER BY path LIMIT ?", (dev["id"], after, limit + 1))
        return {"checking": checking, "items": [dict(r) for r in rows[:limit]],
                "next": rows[limit - 1]["path"] if len(rows) > limit else None}

    def _link_duplicate(self, dev: dict, other: dict, path: str, category: str, meta: dict) -> bool:
        """The same content is already backed up under another path (file was
        moved or copied on the phone): hard-link it instead of re-uploading."""
        try:
            src = self.storage.abs_path(other["location_id"], other["rel_path"])
            rel = device_relative_path(dev["folder"], category, path)
            if is_sealed(src):
                rel = self.vault.sealed_name(rel)
            dst = self.storage.abs_path(other["location_id"], rel)
            if not src.exists() or src.stat().st_size != disk_size(src, other["size"]):
                return False
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                return False
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)
        except (OSError, StorageError):
            return False
        now = time.time()
        self.db.execute(
            "INSERT OR REPLACE INTO files(device_id, path, category, size, mtime, sha256, location_id, rel_path, "
            "backed_up_at, last_seen, deleted_on_device, mirrored, checked_at, verified_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,0,0,?,?)",
            (dev["id"], path, category, other["size"], float(meta.get("mtime") or other["mtime"]), other["sha256"],
             other["location_id"], rel, now, now, other["checked_at"], other["verified_at"]))
        return True

    def _link_restored_small_copy(self, dev: dict, others: list, sha: str, path: str, meta: dict) -> bool:
        """The phone holds the phone-sized copy of a video restored from another phone's backup:
        file the original under this phone too, and remember that the phone already has the small copy."""
        t = self.db.one(f"SELECT * FROM transcodes WHERE device_id IN ({','.join('?' * len(others))}) "
                        "AND out_sha256=? LIMIT 1", (*others, sha))
        if not t:
            return False
        orig = self.db.one("SELECT * FROM files WHERE device_id=? AND sha256=? LIMIT 1", (t["device_id"], t["orig_sha256"]))
        if not orig or not self._link_duplicate(dev, dict(orig), path, "videos", meta):
            return False
        now = time.time()
        self.db.execute(
            "INSERT OR REPLACE INTO transcodes(device_id, orig_sha256, path, state, location_id, out_rel, out_sha256, "
            "out_size, orig_size, encoder, progress, created, updated) VALUES (?,?,?,'delivered',?,?,?,?,?,?,1,?,?)",
            (dev["id"], t["orig_sha256"], path, t["location_id"], t["out_rel"], t["out_sha256"], t["out_size"],
             t["orig_size"], t["encoder"], now, now))
        return True

    def mark_deleted(self, dev: dict, paths: list) -> dict:
        n = 0
        for p in paths[:20000]:
            n += self.db.execute("UPDATE files SET deleted_on_device=1 WHERE device_id=? AND path=?",
                                 (dev["id"], str(p))).rowcount
        return {"marked": n}

    # ================================================================= uploads
    def create_upload(self, dev: dict, body: dict) -> dict:
        path = str(body.get("path", ""))
        category = str(body.get("category", ""))
        sha = str(body.get("sha256", "")).lower()
        try:
            size = int(body.get("size"))
            mtime = float(body.get("mtime", time.time()))
            phone_path_parts(path)
        except (TypeError, ValueError, StorageError):
            raise ApiError(400, "bad_request", "invalid path/size/mtime") from None
        if category not in CATEGORIES or not _SHA_RE.match(sha) or size < 0:
            raise ApiError(400, "bad_request", "invalid category or sha256")
        existing = self.db.one("SELECT * FROM uploads WHERE device_id=? AND sha256=? AND path=?",
                               (dev["id"], sha, path))
        if existing:
            try:
                part = self.storage.abs_path(existing["location_id"], existing["rel_part"])
                self.take_over_upload(existing["id"])
                return {"id": existing["id"], "offset": self.upload_size(existing, part)}
            except StorageError:
                self._drop_upload(existing)
        now = time.time()
        uid = secrets.token_urlsafe(12)
        try:
            sealed = self.vault.seal_new()
            loc = self.storage.choose(category, size)
            rel_part = f"{dev['folder']}/.incoming/{uid}{SEALED if sealed else '.part'}"
            part = self.storage.abs_path(loc, rel_part)
            if sealed:
                self.vault.put_on(loc, self.storage.root(loc))
            part.parent.mkdir(parents=True, exist_ok=True)
            if sealed:
                rel = device_relative_path(dev["folder"], category, path)
                self.vault.create(part, size, self.details(rel, mtime, size, sha, now, False))
            else:
                part.touch()
        except StorageError as e:
            self.events.log(str(e), "error", dev["id"])
            raise ApiError(507, "storage_unavailable", str(e)) from None
        self.db.execute("INSERT INTO uploads(id, device_id, path, category, size, mtime, sha256, location_id, "
                        "rel_part, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (uid, dev["id"], path, category, size, mtime, sha, loc, rel_part, now, now))
        self._session_progress(dev["id"], current=path)
        return {"id": uid, "offset": 0}

    def get_upload(self, dev: dict, uid: str) -> dict:
        row = self.db.one("SELECT * FROM uploads WHERE id=? AND device_id=?", (uid, dev["id"]))
        if not row:
            raise ApiError(404, "unknown_upload")
        return dict(row)

    def upload_part_path(self, up: dict) -> Path:
        try:
            return self.storage.abs_path(up["location_id"], up["rel_part"])
        except StorageError as e:
            raise ApiError(507, "storage_unavailable", str(e)) from None

    def upload_size(self, up, part: Path) -> int:
        """How much of an upload is here.  The end of an encrypted one waits in memory until a whole piece can be
        written; after a restart the phone sends those last bytes again."""
        if not part.exists():
            return 0
        if not is_sealed(part):
            return part.stat().st_size
        whole, (at, tail) = written(part, up["size"]), self._tails.get(up["id"], (0, b""))
        return whole + len(tail) if at == whole else whole

    def upload_lock(self, uid: str) -> threading.Lock:
        return self._lock_for(self._upload_locks, uid)

    @contextmanager
    def receiving_upload(self, uid: str, connection: socket.socket):
        """The newest connection may send an upload; an older one is ended."""
        lock = self.upload_lock(uid)
        if not lock.acquire(blocking=False):
            self.take_over_upload(uid)
            if not lock.acquire(blocking=False):
                raise ApiError(409, "busy", "upload in progress on another connection")
        with self._locks_guard:
            self._receiving[uid] = connection
        try:
            yield
        finally:
            with self._locks_guard:
                self._receiving.pop(uid, None)
            lock.release()

    def take_over_upload(self, uid: str, wait: float = 15) -> None:
        """Ends the connection that is sending this upload.  When Wi-Fi drops without a goodbye, it would look alive for
        minutes, and the phone couldn't go on over a new one.  What was written is kept; at most 1 MB is sent again."""
        with self._locks_guard:
            old = self._receiving.get(uid)
            if old is None:
                return  # nobody is sending.  (The upload may be locked because it is being completed.)
            try:
                # Not old.shutdown(): for TLS, that would let the other thread read encrypted bytes as content.
                # (Windows doesn't wake the other thread; there the phone still has to wait.)
                socket.socket.shutdown(old, socket.SHUT_RDWR)
            except OSError:
                pass  # closed already
        lock = self.upload_lock(uid)
        if lock.acquire(timeout=wait):  # the last bytes are written
            lock.release()

    def write_upload(self, dev: dict, up: dict, offset: int, length: int, stream) -> int:
        """Append `length` bytes from `stream` at `offset`.  Returns the new size.
        Raises ApiError(409) if offset does not match what we already have."""
        part = self.upload_part_path(up)
        current = self.upload_size(up, part)
        if offset != current:
            raise ApiError(409, "offset_mismatch", "resume from the given offset", offset=current)
        if offset + length > up["size"]:
            raise ApiError(400, "too_large", "more data than announced")
        hasher = self._hashers.get(up["id"])
        if offset == 0:
            hasher = (hashlib.sha256(), 0)
        if hasher and hasher[1] != offset:
            hasher = None  # resumed after a restart: re-hash on completion
        h = hasher[0] if hasher else None
        remaining = length
        sealed = is_sealed(part)
        at, tail = self._tails.pop(up["id"], (0, b""))
        with self.vault.append(part, up["size"], tail if at + len(tail) == offset else b"") if sealed else open(part, "ab") as f:
            try:
                while remaining > 0:
                    chunk = stream.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    if h is not None:
                        h.update(chunk)
                    remaining -= len(chunk)
                    self._session_progress(dev["id"], add_bytes=len(chunk))
            finally:
                if sealed and f.tail:
                    self._tails[up["id"]] = (f.whole, f.tail)
        new_size = offset + (length - remaining)
        if h is not None:
            self._hashers[up["id"]] = (h, new_size)
        else:
            self._hashers.pop(up["id"], None)
        self.db.execute("UPDATE uploads SET updated=? WHERE id=?", (time.time(), up["id"]))
        if remaining:
            raise ConnectionError("client disconnected during upload")
        return new_size

    def complete_upload(self, dev: dict, uid: str) -> dict:
        with self.upload_lock(uid):
            up = self.get_upload(dev, uid)
            part = self.upload_part_path(up)
            size = self.upload_size(up, part)
            if size != up["size"]:
                raise ApiError(409, "incomplete", "upload is not complete", offset=size)
            hasher = self._hashers.pop(uid, None)
            try:
                digest = hasher[0].hexdigest() if hasher and hasher[1] == size else sha256_file(part, self.vault.open)
            except Damaged:
                digest = ""
            if digest != up["sha256"]:
                self._drop_upload(up)
                self.events.log(f"Checksum mismatch for {up['path']} - the phone will send it again",
                                "warning", dev["id"])
                raise ApiError(422, "hash_mismatch", "data corrupted in transfer, upload again")
            with open(part, "rb+") as f:
                os.fsync(f.fileno())
            with self._lock_for(self._device_locks, dev["id"]):
                result = self._store(dev, up, part)
        self._upload_locks.pop(uid, None)
        return result

    def _store(self, dev: dict, up: dict, part: Path) -> dict:
        now = time.time()
        category, path, sha = up["category"], up["path"], up["sha256"]
        snapshot = category in SNAPSHOT_CATEGORIES
        old = self.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (dev["id"], path))
        if old and (old["problem"] or self.checker.state(old, full=False) or self._drive_removed(old)):
            self.checker.set_aside(old)  # missing or damaged: the new upload takes its place
            old = None
        if old and old["sha256"] == sha:
            part.unlink(missing_ok=True)
            self.db.execute("DELETE FROM uploads WHERE id=?", (up["id"],))
            self.db.execute("UPDATE files SET last_seen=?, deleted_on_device=0 WHERE device_id=? AND path=?",
                            (now, dev["id"], path))
            return {"status": "stored", "duplicate": True, "transcode": False}

        rel = device_relative_path(dev["folder"], category, path, snapshot_ts=now if snapshot else None)
        root, sealed = self.storage.root(up["location_id"]), is_sealed(part)
        if sealed:
            self.vault.set_meta(part, self.details(rel, up["mtime"], up["size"], sha, now, snapshot))
        if old:
            self._archive_old_version(dev, dict(old), snapshot, now)
        rel = self.free_name(root, rel, sealed)
        final = root / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, final)
        if not sealed:  # an encrypted file has its date inside
            try:
                os.utime(final, (up["mtime"], up["mtime"]))
            except OSError:
                pass
        self.db.execute(
            "INSERT OR REPLACE INTO files(device_id, path, category, size, mtime, sha256, location_id, rel_path, "
            "backed_up_at, last_seen, deleted_on_device, mirrored, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?,0,0,?)",
            (dev["id"], path, category, up["size"], up["mtime"], sha, up["location_id"], rel, now, now, now))
        self.db.execute("DELETE FROM uploads WHERE id=?", (up["id"],))
        self._session_progress(dev["id"], add_files=1)
        transcode = False
        tc = self.config.transcode()
        if category == "videos" and tc.get("enabled") and dev.get("wants_transcodes", 1):
            self.transcoder.enqueue(dev["id"], sha, path, up["size"])
            transcode = True
        if self.config.get("mirror_location"):
            self.mirror.wake.set()
        if sealed != self.vault.on:  # encryption was turned on or off while the file was on its way
            self.sealer.wake.set()
        return {"status": "stored", "duplicate": False, "transcode": transcode}

    def _archive_old_version(self, dev: dict, old: dict, snapshot: bool, now: float) -> None:
        if snapshot:
            # snapshots already have unique, timestamped names: just keep the file
            new_rel = old["rel_path"]
        else:
            try:
                root = self.storage.root(old["location_id"])
            except StorageError:
                return
            src = root / old["rel_path"]
            if not src.exists():
                return
            if not self.config.get("keep_versions", True):
                src.unlink(missing_ok=True)
                return
            stem, ext = os.path.splitext(old["rel_path"])
            device_part, _, rest = stem.partition("/")
            stamp = time.strftime("%Y-%m-%d %H-%M-%S", time.localtime(old["backed_up_at"]))
            new_rel = f"{device_part}/.versions/{rest} ({stamp}){ext}"
            dst = root / new_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)
        self.db.execute("INSERT INTO versions(device_id, path, sha256, size, location_id, rel_path, archived_at) "
                        "VALUES (?,?,?,?,?,?,?)", (dev["id"], old["path"], old["sha256"], old["size"],
                                                   old["location_id"], new_rel, now))

    def _drop_upload(self, up) -> None:
        try:
            self.storage.abs_path(up["location_id"], up["rel_part"]).unlink(missing_ok=True)
        except (OSError, StorageError):
            pass
        self.db.execute("DELETE FROM uploads WHERE id=?", (up["id"],))
        self._hashers.pop(up["id"], None)
        self._tails.pop(up["id"], None)

    # ============================================================== transcodes
    def transcodes_for(self, dev: dict) -> dict:
        # Videos whose original is bad have to be sent again first; the phone shouldn't wait for them now.
        pending = self.db.one("SELECT COUNT(*) AS n FROM transcodes t WHERE device_id=? AND state IN "
                              "('queued','running') AND NOT EXISTS (SELECT 1 FROM files f WHERE f.device_id=t.device_id "
                              "AND f.sha256=t.orig_sha256 AND f.problem IS NOT NULL)", (dev["id"],))["n"]
        items = [
            {"orig_sha256": r["orig_sha256"], "path": r["path"], "out_sha256": r["out_sha256"],
             "out_size": r["out_size"], "orig_size": r["orig_size"]}
            for r in self.db.query("SELECT * FROM transcodes WHERE device_id=? AND state='done' ORDER BY updated",
                                   (dev["id"],))
            if self._may_replace(dev, r["orig_sha256"])
        ]
        return {"pending": pending if self.config.transcode().get("enabled") else 0, "items": items}

    def _may_replace(self, dev: dict, sha: str) -> bool:
        """Quick look before a small copy is offered; the full check comes when the phone fetches it."""
        rows = self.db.query("SELECT * FROM files WHERE device_id=? AND sha256=?", (dev["id"], sha))
        # No such file any more: it changed on the phone, which finds that out and discards the small copy.
        return not rows or any(not r["problem"] and self.checker.state(r, full=False) == "" for r in rows)

    def transcode_job(self, dev: dict, sha: str) -> dict:
        row = self.db.one("SELECT * FROM transcodes WHERE device_id=? AND orig_sha256=?", (dev["id"], sha))
        if not row:
            raise ApiError(404, "unknown_transcode")
        return dict(row)

    def transcode_output(self, dev: dict, sha: str) -> Path:
        job = self.transcode_job(dev, sha)
        if job["state"] != "done":
            raise ApiError(409, "not_ready")
        if not self.checker.release_original(dev["id"], sha) or not self._may_replace(dev, sha):
            raise ApiError(409, "original_not_safe", f"The PC can't confirm that the original of "
                           f"{Path(job['path']).name} is safe, so the phone keeps it.")
        try:
            return self.storage.abs_path(job["location_id"], job["out_rel"])
        except StorageError as e:
            raise ApiError(507, "storage_unavailable", str(e)) from None

    def transcode_finished(self, dev: dict, sha: str, replaced: bool) -> dict:
        job = self.transcode_job(dev, sha)
        keep = replaced and self.config.transcode().get("keep_small_copies", True)
        if job.get("out_rel") and job.get("location_id") and not keep:
            try:
                self.storage.abs_path(job["location_id"], job["out_rel"]).unlink(missing_ok=True)
            except StorageError:
                pass
        state = "delivered" if replaced else "discarded"
        self.db.execute("UPDATE transcodes SET state=?, updated=? WHERE device_id=? AND orig_sha256=?",
                        (state, time.time(), dev["id"], sha))
        if replaced:
            saved = (job["orig_size"] or 0) - (job["out_size"] or 0)
            self.events.log(f"Phone now keeps the small version of {Path(job['path']).name} "
                            f"(freed {saved / 1e6:.0f} MB on the phone)", device_id=dev["id"])
        return {"ok": True}

    # ================================================================= restore
    def restore_source_ids(self, dev: dict) -> list[str]:
        """Backups this phone may restore: its own, and every phone's if the PC allowed it."""
        row = self.db.one("SELECT restore_access FROM devices WHERE id=?", (dev["id"],))
        if row and row["restore_access"]:
            return [r["id"] for r in self.db.query("SELECT id FROM devices ORDER BY paired_at")]
        return [dev["id"]]

    def _restore_source(self, dev: dict, source_id: str) -> dict:
        src = self.db.one("SELECT * FROM devices WHERE id=?", (source_id,))
        if not src:
            raise ApiError(404, "unknown_device", "That backup no longer exists on the PC.")
        if source_id not in self.restore_source_ids(dev):
            raise ApiError(403, "restore_not_allowed",
                           f"Restoring '{src['name']}' is not allowed for this phone. On the PC, open "
                           f"Phones and allow “{dev['name']}” to restore other phones' backups.")
        return dict(src)

    def restore_sources(self, dev: dict) -> dict:
        allowed = set(self.restore_source_ids(dev))
        out = []
        for d in self.db.query("SELECT * FROM devices ORDER BY paired_at"):
            item = {"id": d["id"], "name": d["name"], "model": d["model"], "os": d["os"],
                    "last_backup": d["last_backup_finished"], "this_phone": d["id"] == dev["id"],
                    "allowed": d["id"] in allowed, "categories": {}}
            if item["allowed"]:
                # deleted_*: backed up, then deleted on that phone (e.g. to free up space)
                for r in self.db.query(
                        "SELECT category, SUM(deleted_on_device=0) AS n, COALESCE(SUM(CASE WHEN deleted_on_device=0 "
                        "THEN size END),0) AS bytes, SUM(deleted_on_device=1) AS dn, COALESCE(SUM(CASE WHEN "
                        "deleted_on_device=1 THEN size END),0) AS dbytes FROM files WHERE device_id=? GROUP BY category",
                        (d["id"],)):
                    item["categories"][r["category"]] = {"files": r["n"], "bytes": r["bytes"],
                                                         "deleted_files": r["dn"], "deleted_bytes": r["dbytes"]}
                item["small_video_bytes"] = self.db.one(
                    "SELECT COALESCE(SUM(t.out_size),0) AS b FROM transcodes t JOIN files f ON f.device_id=t.device_id "
                    "AND f.sha256=t.orig_sha256 WHERE t.device_id=? AND t.state IN ('done','delivered') "
                    "AND t.out_rel IS NOT NULL AND f.deleted_on_device=0", (d["id"],))["b"]
            out.append(item)
        return {"sources": out, "restore_access": len(allowed) > 1 or allowed != {dev["id"]}}

    def restore_manifest(self, dev: dict, source_id: str, categories: list[str], after: str = "",
                         limit: int = 2000, include_deleted: bool = False) -> dict:
        """One page of the files a phone can restore from `source_id`'s backup (sorted by path).
        Files deleted on that phone since they were backed up are left out unless include_deleted."""
        src = self._restore_source(dev, source_id)
        cats = [c for c in categories if c in CATEGORIES] or list(CATEGORIES)
        limit = max(1, min(int(limit), 5000))
        if not after:
            whose = "its own" if src["id"] == dev["id"] else f"{src['name']}'s"
            self.events.log(f"'{dev['name']}' is restoring {whose} backup", device_id=dev["id"])
        items, more = self._restore_items(
            f"f.device_id=? AND (f.deleted_on_device=0 OR ?) AND f.path > ? AND f.category IN ({','.join('?' * len(cats))})",
            (src["id"], int(bool(include_deleted)), after, *cats), "f.path", limit)
        return {"items": items, "next": items[-1]["path"] if more else None}

    def _restore_items(self, where: str, args: tuple, order: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
        """Backed-up files the way the phone needs them to fetch and check them, and whether there are more."""
        rows = self.db.query(
            "SELECT f.path, f.category, f.size, f.mtime, f.sha256, f.deleted_on_device, t.out_sha256, t.out_size, "
            "t.location_id AS t_loc, t.out_rel FROM files f LEFT JOIN transcodes t ON t.device_id=f.device_id "
            f"AND t.orig_sha256=f.sha256 AND t.state IN ('done','delivered') WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*args, limit + 1, offset))
        items = []
        for r in rows[:limit]:
            item = {"path": r["path"], "category": r["category"], "size": r["size"], "mtime": r["mtime"],
                    "sha256": r["sha256"], "deleted": bool(r["deleted_on_device"]), "small": None}
            if r["out_sha256"]:
                # "available": the PC still has the phone-sized copy.  Even when it doesn't, the phone
                # can tell that a file it has is that copy (and needn't download the original).
                try:
                    have = bool(r["out_rel"]) and self.storage.abs_path(r["t_loc"], r["out_rel"]).exists()
                except StorageError:
                    have = False
                item["small"] = {"sha256": r["out_sha256"], "size": r["out_size"], "available": have}
            items.append(item)
        return items, len(rows) > limit

    def browse(self, source_id: str, path: str = "", search: str = "", only_deleted: bool = False,
               categories: list[str] | None = None, offset: int = 0, limit: int = 500) -> dict:
        """What is in one folder of a phone's backup, newest files first.  With `search`: the files in it and below
        whose path contains every word.  only_deleted: just what is no longer on the phone."""
        cats = [c for c in categories or [] if c in CATEGORIES] or list(CATEGORIES)
        limit, offset = max(1, min(int(limit), 1000)), max(0, int(offset))
        where, args = f"f.device_id=? AND f.category IN ({','.join('?' * len(cats))})", [source_id, *cats]
        if only_deleted:
            where += " AND f.deleted_on_device=1"
        prefix = path.strip("/") + "/" if path.strip("/") else ""
        if prefix:
            where += " AND f.path >= ? AND f.path < ?"
            args += [prefix, prefix[:-1] + "0"]  # "0" comes right after "/"
        words = search.split()
        for w in words:
            where += " AND f.path LIKE ? ESCAPE '!'"
            args.append("%" + re.sub(r"([!%_])", r"!\1", w) + "%")
        folders = []
        if not words:
            rest = f"substr(f.path, {len(prefix) + 1})"
            if not offset:
                folders = [{"name": r["name"], "path": prefix + r["name"], "files": r["n"], "bytes": r["bytes"]}
                           for r in self.db.query(
                               f"SELECT substr({rest}, 1, instr({rest}, '/') - 1) AS name, COUNT(*) AS n, SUM(f.size) AS bytes "
                               f"FROM files f WHERE {where} AND instr({rest}, '/') > 0 GROUP BY 1 "
                               "ORDER BY 1 COLLATE NOCASE", tuple(args))]
            where += f" AND instr({rest}, '/') = 0"
        files, more = self._restore_items(where, tuple(args), "f.mtime DESC, f.path", limit, offset)
        return {"folders": folders, "files": files, "more": more}

    def restore_browse(self, dev: dict, source_id: str, path: str, search: str, only_deleted: bool,
                       categories: list[str], offset: int, limit: int) -> dict:
        """`browse` for a phone, if it may restore that backup."""
        src = self._restore_source(dev, source_id)
        key, now = (dev["id"], src["id"]), time.time()
        if now - self._browse_noted.get(key, 0) > 3600:
            self._browse_noted[key] = now
            whose = "its own" if src["id"] == dev["id"] else f"{src['name']}'s"
            self.events.log(f"'{dev['name']}' is looking through {whose} backup", device_id=dev["id"])
        return self.browse(src["id"], path, search, only_deleted, categories, offset, limit)

    def _good_copy(self, device_id: str, path: str) -> tuple[dict, Path]:
        """A backed-up file and where to read it, after reading it completely to be sure that it is right."""
        dev = self.db.one("SELECT * FROM devices WHERE id=?", (device_id,))
        if not dev:
            raise ApiError(404, "unknown_device", "That backup no longer exists on the PC.")
        file = self.restore_file(dict(dev), device_id, path, small=False, verify=True)
        return dict(self.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (device_id, path))), file

    def save_copy(self, device_id: str, path: str, folder: Path | None = None) -> Path:
        """Copies one backed-up file to Downloads (or `folder`) on this PC.  Slow for big files."""
        row, file = self._good_copy(device_id, path)
        folder = folder or self.link.folder()
        if shutil.disk_usage(folder).free < row["size"] + (100 << 20):
            raise ApiError(507, "disk_full", "There is not enough free space on this PC.")
        with self._save_lock:
            dest = unique_path(folder, path.rsplit("/", 1)[-1])
            part = dest.with_name(dest.name + ".part")
            part.touch()
        try:
            self.vault.copy(file, part, row["size"], None)
            os.utime(part, (row["mtime"], row["mtime"]))
            os.replace(part, dest)
        finally:
            part.unlink(missing_ok=True)
        return dest

    def put_back(self, device_id: str, path: str) -> dict:
        """Sends one backed-up file to the connected phone, into the folder where it was."""
        row, file = self._good_copy(device_id, path)
        folder, _, name = path.rpartition("/")
        return self.link.offer_file(device_id, file, folder, name=name, mtime=row["mtime"], sha256=row["sha256"],
                                    size=row["size"], stored=True)

    def restore_file(self, dev: dict, source_id: str, path: str, small: bool, verify: bool = False) -> Path:
        """Where to read a backed-up file from.  When the drive it was stored on is gone, or the file there is
        missing or damaged, that is the mirror drive or any other copy.
        verify: the phone got wrong content.  Read our copies completely, and only offer one that is right."""
        src = self._restore_source(dev, source_id)
        row = self.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (src["id"], path))
        if not row:
            raise ApiError(404, "unknown_file")
        try:
            if small:
                t = self.db.one("SELECT * FROM transcodes WHERE device_id=? AND orig_sha256=? AND "
                                "state IN ('done','delivered') AND out_rel IS NOT NULL", (src["id"], row["sha256"]))
                if not t:
                    raise ApiError(404, "no_small_copy")
                p = self.storage.abs_path(t["location_id"], t["out_rel"])
                if verify and sha256_file(p, self.vault.open) != t["out_sha256"]:
                    raise ApiError(404, "file_damaged", "The PC's small copy of this video is damaged.")
                return p
        except (OSError, StorageError) as e:
            raise ApiError(507, "storage_unavailable", str(e)) from None
        state = self.checker.confirm(row, full=True) if verify else row["problem"] or self.checker.state(row, full=False)
        if state == "":
            return self.storage.abs_path(row["location_id"], row["rel_path"])
        other = self.checker.find_copy(row, full=verify)
        if other:
            self._note_other_copy(dev, row)
            return other
        if state:
            raise ApiError(404, f"file_{state}", f"The PC's copy is {state}, and there is no other one.")
        try:
            self.storage.root(row["location_id"])
        except StorageError as e:
            raise ApiError(507, "storage_unavailable", str(e)) from None
        raise ApiError(507, "storage_unavailable", "The PC can't read this file now.")

    def _note_other_copy(self, dev: dict, row) -> None:
        """Say once per hour and drive that a restore doesn't use the main copies."""
        key, now = (dev["id"], row["location_id"]), time.time()
        if now - self._other_copy_noted.get(key, 0) > 3600:
            self._other_copy_noted[key] = now
            loc = self.storage.location(row["location_id"])
            self.events.log(f"Restoring from the mirror drive or another copy, because files on "
                            f"'{loc['label'] if loc else 'a removed drive'}' can't be used", "warning", dev["id"])

    def restore_read_failed(self, source_id: str, path: str) -> None:
        """The drive gave an error in the middle of a file: find out what is wrong, so the phone's next try gets a
        repaired file or another copy instead of stopping at the same spot."""
        row = self.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (source_id, path))
        if row:
            self.checker.confirm(row, full=True)

    # ================================================================== status
    def device_status(self, dev: dict) -> dict:
        s = self.db.one("SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS bytes FROM files WHERE device_id=?",
                        (dev["id"],))
        return {"server": self.hello(), "device": {"id": dev["id"], "name": dev["name"]},
                "files": s["n"], "bytes": s["bytes"], "last_backup": dev.get("last_backup_finished"),
                "locations": [{"label": l["label"], "online": l["online"], "free": l["free"]}
                              for l in self.storage.all_status()]}
