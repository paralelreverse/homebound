"""SQLite state: paired devices, the index of backed-up files, transcode jobs."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    model TEXT,
    os TEXT,
    folder TEXT NOT NULL UNIQUE,
    key_hash TEXT NOT NULL,
    paired_at REAL NOT NULL,
    last_seen REAL,
    last_ip TEXT,
    wants_transcodes INTEGER NOT NULL DEFAULT 1,
    session_started REAL,
    last_backup_started REAL,
    last_backup_finished REAL,
    last_backup_status TEXT,
    last_backup_stats TEXT
);

CREATE TABLE IF NOT EXISTS pairing_tokens (
    token_hash TEXT PRIMARY KEY,
    created REAL NOT NULL,
    expires REAL NOT NULL
);

-- One row per file path on a phone (the newest backed-up version).
CREATE TABLE IF NOT EXISTS files (
    device_id TEXT NOT NULL,
    path TEXT NOT NULL,
    category TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    sha256 TEXT NOT NULL,
    location_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    backed_up_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    deleted_on_device INTEGER NOT NULL DEFAULT 0,
    mirrored INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (device_id, path)
);
CREATE INDEX IF NOT EXISTS files_by_hash ON files (device_id, sha256);
CREATE INDEX IF NOT EXISTS files_unmirrored ON files (mirrored);

-- Older versions of files that later changed on the phone.
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    location_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    archived_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS versions_by_hash ON versions (device_id, sha256);

CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    path TEXT NOT NULL,
    category TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    sha256 TEXT NOT NULL,
    location_id TEXT NOT NULL,
    rel_part TEXT NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS uploads_by_file ON uploads (device_id, sha256, path);

-- GPU downscaling jobs.  orig_sha256 identifies the original video.
-- state: queued | running | done | delivered | skipped | failed | discarded
CREATE TABLE IF NOT EXISTS transcodes (
    device_id TEXT NOT NULL,
    orig_sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    state TEXT NOT NULL,
    location_id TEXT,
    out_rel TEXT,
    out_sha256 TEXT,
    out_size INTEGER,
    orig_size INTEGER,
    encoder TEXT,
    progress REAL NOT NULL DEFAULT 0,
    error TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (device_id, orig_sha256)
);
CREATE INDEX IF NOT EXISTS transcodes_by_out ON transcodes (device_id, out_sha256);
CREATE INDEX IF NOT EXISTS transcodes_by_state ON transcodes (state);

-- Readable files that were replaced by an encrypted one (or the other way round) and have to go, see seal.py.
CREATE TABLE IF NOT EXISTS leftovers (
    location_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    new_location TEXT NOT NULL,
    new_rel TEXT NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY (location_id, rel_path)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    device_id TEXT,
    message TEXT NOT NULL
);
"""


class Database:
    """A single shared connection guarded by a lock.  SQLite serialises writes
    anyway and our statements are short, so this keeps things simple."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
            self._migrate()

    def _add_column(self, table: str, column: str, decl: str) -> bool:
        cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            return True
        return False

    def _migrate(self) -> None:
        # 1.1: phones that may restore other phones' backups (e.g. a replacement phone)
        self._add_column("devices", "restore_access", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("pairing_tokens", "restore", "INTEGER NOT NULL DEFAULT 0")
        # Backup check (check.py).  problem: NULL, "missing" or "damaged".  checked_at: last looked at, or received;
        # verified_at: last time the content was read back from the drive and had the right SHA-256.
        self._add_column("files", "problem", "TEXT")
        self._add_column("files", "checked_at", "REAL NOT NULL DEFAULT 0")
        self._add_column("files", "verified_at", "REAL NOT NULL DEFAULT 0")
        self.conn.execute("CREATE INDEX IF NOT EXISTS files_by_check ON files (checked_at)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS files_by_content ON files (sha256)")

        # last_backup_finished is also set when a backup failed; this is the last one that was complete
        if self._add_column("devices", "last_backup_ok", "REAL"):
            self.conn.execute("UPDATE devices SET last_backup_ok = last_backup_finished")

        # Recognising a phone that is paired again.  phone_key: hash of an id that survives reinstalling the app.
        self._add_column("devices", "phone_key", "TEXT")
        # What was known about unpaired phones, in tables of its own, so that nothing else has to skip it.
        for table in self.PER_PHONE:
            self.conn.execute(f"CREATE TABLE IF NOT EXISTS unpaired_{table} AS SELECT * FROM {table} WHERE 0")
            for column in self._columns(table):
                self._add_column(f"unpaired_{table}", column, "")
        for table, column in self.STORED:  # which file is stored in this place?
            self.conn.execute(f"CREATE INDEX IF NOT EXISTS {table}_by_place ON {table} ({column})")

    PER_PHONE = ("devices", "files", "versions", "transcodes")
    # Every table that says where a file is stored, and the column with its place on the drive.
    STORED = [(p + t, c) for p in ("", "unpaired_") for t, c in
              (("files", "rel_path"), ("versions", "rel_path"), ("transcodes", "out_rel"))]

    def _columns(self, table: str) -> list[str]:
        return [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]

    def _move(self, c, device_id: str, source: str, target: str, only: str = "1") -> None:
        for table in self.PER_PHONE:
            cols, key = ", ".join(self._columns(table)), "id" if table == "devices" else "device_id"
            where = f"{key}=?" + (f" AND {only}" if table == "transcodes" else "")
            c.execute(f"INSERT INTO {target}{table}({cols}) SELECT {cols} FROM {source}{table} WHERE {where}", (device_id,))
            c.execute(f"DELETE FROM {source}{table} WHERE {key}=?", (device_id,))

    def set_aside_phone(self, device_id: str) -> None:
        """The phone was unpaired: keep what is known about its backup.  Unfinished video jobs aren't needed."""
        with self.tx() as c:
            self._move(c, device_id, "", "unpaired_", "state NOT IN ('queued','running','failed')")

    def bring_back_phone(self, phone_key: str) -> sqlite3.Row | None:
        with self.tx() as c:
            row = c.execute("SELECT id FROM unpaired_devices WHERE phone_key=? ORDER BY paired_at DESC LIMIT 1",
                            (phone_key,)).fetchone()
            if not row:
                return None
            self._move(c, row["id"], "unpaired_", "")
            return c.execute("SELECT * FROM devices WHERE id=?", (row["id"],)).fetchone()

    def flush(self) -> None:
        """Wait until everything written so far would survive a power cut (normally the last seconds could be lost)."""
        with self._lock:
            self.conn.execute("PRAGMA synchronous=FULL")
            try:
                self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('flushed', ?)", (str(time.time()),))
            finally:
                self.conn.execute("PRAGMA synchronous=NORMAL")

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    @contextmanager
    def tx(self):
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self.conn.close()


class EventLog:
    """Activity log shown in the GUI ("Activity" page) and printed in headless mode."""

    def __init__(self, db: Database, keep: int = 5000):
        self.db = db
        self.keep = keep
        self.listeners: list = []
        self._count = 0

    def log(self, message: str, level: str = "info", device_id: str | None = None) -> None:
        ts = time.time()
        self.db.execute("INSERT INTO events(ts, level, device_id, message) VALUES (?,?,?,?)",
                        (ts, level, device_id, message))
        self._count += 1
        if self._count % 200 == 0:
            self.db.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - ?", (self.keep,))
        for cb in list(self.listeners):
            try:
                cb(ts, level, device_id, message)
            except Exception:  # noqa: BLE001
                pass

    def recent(self, limit: int = 200) -> list[dict]:
        rows = self.db.query(
            "SELECT e.ts, e.level, e.message, d.name AS device FROM events e "
            "LEFT JOIN devices d ON d.id = e.device_id ORDER BY e.id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]
