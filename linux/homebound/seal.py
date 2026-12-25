"""Encrypts what was backed up before encryption was turned on, and the other way round.

Works in the background, one file at a time.  A file is only deleted after its replacement was written, read back from
the drive and compared, and after the list of files is safe on disk.  Copies on the mirror drive are replaced too.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

from . import SNAPSHOT_CATEGORIES
from .check import sha256_from_disk
from .crypt import Damaged, Locked, disk_size, is_sealed, sync_folder
from .storage import SEALED, StorageError, device_relative_path

TMP = ".homebound-new"
ROOM = 100 << 20
SIZES = {"files": ("sha256", "size"), "versions": ("sha256", "size"), "transcodes": ("out_sha256", "out_size")}


class Sealer(threading.Thread):
    def __init__(self, core):
        super().__init__(name="homebound-sealer", daemon=True)
        self.core = core
        self.wake = threading.Event()
        self.stopping = False
        self.waiting = ""       # why some files can't be converted now
        self._working = False
        self._counted = (0.0, {})

    def stop(self):
        self.stopping = True
        self.wake.set()

    def run(self):
        while not self.stopping:
            self.wake.clear()
            try:
                self.convert_all()
            except Exception as e:  # noqa: BLE001 - try again later
                if not self.stopping:
                    self.waiting = f"Stopped: {e}"
                    self.core.events.log(f"Encrypting the backup stopped: {e}", "error")
            self.wake.wait(600)

    # ------------------------------------------------------------- what is there
    def counts(self) -> dict:
        when, counts = self._counted
        if not 0 <= time.time() - when < (2 if self._working else 15):  # 0.2 s for 200,000 files
            total = sealed = 0
            for table, column in self.core.db.STORED:
                r = self.core.db.one(f"SELECT COUNT({column}) AS n, COALESCE(SUM({column} LIKE ?),0) AS s FROM {table}",
                                     ("%" + SEALED,))
                total, sealed = total + r["n"], sealed + r["s"]
            counts = {"total": total, "sealed": sealed}
            self._counted = (time.time(), counts)
        return {**counts, "waiting": self.waiting}

    def forget_counts(self) -> None:
        self._counted = (0.0, {})

    def _go_on(self) -> bool:
        return not self.stopping and self._want == self.core.vault.on

    def _pause(self) -> None:
        """A phone that is backing up needs the drives more."""
        while self.core.checker._busy() and self._go_on():
            time.sleep(0.5)

    # ------------------------------------------------------------- work
    def convert_all(self) -> None:
        core = self.core
        core.vault.reload()
        self._want = want = core.vault.on
        self.forget_counts()
        counts = self.counts()
        todo = counts["total"] - counts["sealed"] if want else counts["sealed"]
        self._sweep()
        if want and core.vault.ready:
            self._seal_damaged()
        if not todo:
            self.waiting = ""
            if self._working:
                self._finished()
            return
        if not core.vault.ready:
            return  # locked: Storage says so
        if not self._working:
            self._working = True
            core.events.log(f"{'Encrypting' if want else 'Decrypting'} {todo:,} files that are already backed up")
        core.vault.put_on_drives(again=False)
        self.waiting, skipped = "", {}
        for table, column in core.db.STORED:
            last = 0
            while self._go_on():
                online = [s["id"] for s in core.storage.all_status() if s["online"]]
                rows = core.db.query(
                    f"SELECT rowid AS rid, *, {column} AS rel FROM {table} WHERE rowid > ? AND ({column} LIKE ?) = ? "
                    f"AND location_id IN ({','.join('?' * len(online))}) ORDER BY rowid LIMIT 100",
                    (last, "%" + SEALED, int(not want), *online))
                if not rows:
                    break
                size = 0
                for row in rows:
                    self._pause()
                    if not self._go_on():
                        break
                    last = row["rid"]
                    try:
                        why = self._convert(table, column, row)
                    except (Damaged, Locked, StorageError, OSError) as e:
                        why = str(e) or type(e).__name__
                    if why:
                        skipped[why] = skipped.get(why, 0) + 1
                    size += row[SIZES[table.removeprefix("unpaired_")][1]] or 0
                    if size > 1 << 30:
                        self._sweep()
                        size = 0
                self._sweep()
        self.forget_counts()
        if not self._go_on():
            self.wake.set()  # turned on or off meanwhile
            return
        counts = self.counts()
        left = counts["total"] - counts["sealed"] if want else counts["sealed"]
        if left:
            why = max(skipped, key=skipped.get) if skipped else "their drive isn't connected"
            self.waiting = f"{left:,} can't be converted now: {why}"
        else:
            self._finished()

    def _seal_damaged(self) -> None:
        """Damaged files are kept (see Checker.set_aside), but they don't have to stay readable either."""
        core, vault = self.core, self.core.vault
        for s in core.storage.all_status():
            root = Path(s["path"])
            for (folder,) in core.db.query("SELECT folder FROM devices") if s["online"] else []:
                for base, _dirs, files in os.walk(root / folder / ".damaged"):
                    for old in (Path(base) / f for f in files if not is_sealed(f) and not f.endswith(TMP)):
                        rel, st = old.relative_to(root).as_posix(), old.stat()
                        new = root / vault.sealed_name(rel).replace("/", "/.damaged/", 1)
                        new.parent.mkdir(parents=True, exist_ok=True)
                        tmp = new.with_name(new.name + TMP)
                        try:
                            vault.put_on(s["id"], root)
                            digest = vault.copy(old, tmp, st.st_size, core.details(rel, st.st_mtime, st.st_size, "", time.time(),
                                                                                   False), self._go_on)
                            if sha256_from_disk(tmp, opener=lambda p: vault.open(p, True)) == digest:
                                os.replace(tmp, new)
                                sync_folder(new.parent)
                                old.unlink()
                                self._prune(root, old.parent)
                        except (OSError, StorageError):
                            continue  # perhaps the drive can't read it any more
                        finally:
                            tmp.unlink(missing_ok=True)

    def _finished(self) -> None:
        self._working = False
        core = self.core
        if self._want and core.vault.on:
            core.events.log("All backed-up files are encrypted now")
            n, names = self._unknown()
            if n:
                core.events.log(f"{n:,} files in the backup folders aren't encrypted, because Proto-link doesn't know them "
                                f"(for example {', '.join(names)}). Delete or move them if nobody else may read them", "warning")
        elif not self._want:
            core.events.log("No backed-up file is encrypted any more")

    def _unknown(self) -> tuple[int, list[str]]:
        """Readable files in the phones' folders that aren't in any list, such as those of a phone that was removed."""
        core, n, names = self.core, 0, []
        for s in core.storage.all_status():
            if not s["online"]:
                continue
            root = Path(s["path"])
            for (folder,) in core.db.query("SELECT folder FROM devices UNION SELECT folder FROM unpaired_devices"):
                for base, _dirs, files in os.walk(root / folder):
                    for f in files:
                        rel = (Path(base) / f).relative_to(root).as_posix()
                        if self.stopping:
                            return 0, []
                        if is_sealed(f) or f.endswith((TMP, ".part")) or self._tracked(s["id"], rel) or \
                                core.db.one("SELECT 1 FROM leftovers WHERE location_id=? AND rel_path=?", (s["id"], rel)):
                            continue
                        n += 1
                        if len(names) < 3:
                            names.append(f)
        return n, names

    def _tracked(self, loc: str, rel: str) -> bool:
        return any(self.core.db.one(f"SELECT 1 FROM {t} WHERE location_id=? AND {c}=? LIMIT 1", (loc, rel))
                   for t, c in self.core.db.STORED)

    def _convert(self, table: str, column: str, row) -> str:
        """Replaces one file.  Returns why it wasn't possible, or ""."""
        core, vault, want = self.core, self.core.vault, self._want
        kind = table.removeprefix("unpaired_")
        sha_col, size_col = SIZES[kind]
        if kind == "files" and row["problem"]:
            return "they are missing or damaged"
        root = core.storage.root(row["location_id"])
        src = root / row["rel"]
        if not src.exists():
            if kind == "files" and table == "files":
                core.checker.confirm(row, full=False)
            return "they are missing or damaged"
        plain, meta = self._names(table, kind, row, src)
        rel = core.free_name(root, plain, want)
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + TMP)
        size, sha = row[size_col], row[sha_col]
        if kind != "files" and not is_sealed(row["rel"]):
            size = src.stat().st_size
        try:
            twin = self._twin(table, column, row, src, root) if want else None
            if twin:
                try:
                    os.link(twin, tmp)
                except OSError:
                    twin = None
            if not twin:
                if shutil.disk_usage(root).free < disk_size(SEALED, size) + ROOM:
                    return "there isn't enough free space on the drive"
                digest = vault.copy(src, tmp, size, meta if want else None, self._go_on)
                if digest != sha:
                    if kind == "files":
                        tmp.unlink()
                        if table == "files":
                            core.checker.confirm(row, full=True)
                        return "they are missing or damaged"
                    sha = digest  # nobody can repair an old version: keep it as it is
            if sha256_from_disk(tmp, self._go_on, opener=lambda p: vault.open(p, want)) != sha:
                return "the drive doesn't store files correctly" if self._go_on() else "stopped"
            if not want and meta.get("mtime") is not None:
                os.utime(tmp, (meta["mtime"], meta["mtime"]))
            sync_folder(dst.parent)
            now = time.time()
            with core._lock_for(core._device_locks, row["device_id"]):
                with core.db.tx() as c:
                    checked = f", problem=NULL, checked_at={now}, verified_at={now}" if kind == "files" else ""
                    n = c.execute(f"UPDATE {table} SET {column}=?{checked} WHERE rowid=? AND device_id=? AND location_id=? "
                                  f"AND {column}=?", (rel, row["rid"], row["device_id"], row["location_id"], row["rel"])).rowcount
                    if not n:
                        return ""  # replaced by a newer version, or the phone was unpaired meanwhile
                    self._remember(c, row, rel, size)
                    os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)
        sync_folder(dst.parent)
        return ""

    def _names(self, table: str, kind: str, row, src: Path) -> tuple[str, dict]:
        """The name of the file when it isn't encrypted, and the details that an encrypted file carries."""
        core = self.core
        prefix = "unpaired_" if table.startswith("unpaired_") else ""
        if self._want:
            snapshot = kind == "files" and row["category"] in SNAPSHOT_CATEGORIES or \
                kind == "versions" and "/.versions/" not in row["rel"]
            plain = row["rel"]
            saved = {"files": "backed_up_at", "versions": "archived_at", "transcodes": "updated"}[kind]
            return plain, core.details(plain, src.stat().st_mtime, row[SIZES[kind][1]], row[SIZES[kind][0]], row[saved], snapshot)
        meta = core.vault.meta(src)
        if kind == "files":  # a file that was moved on the phone still has its earlier name in there
            folder = core.db.one(f"SELECT folder FROM {prefix}devices WHERE id=?", (row["device_id"],))
            folder = folder["folder"] if folder else row["rel"].partition("/")[0]
            snapshot = row["backed_up_at"] if row["category"] in SNAPSHOT_CATEGORIES else None
            meta["path"] = device_relative_path(folder, row["category"], row["path"], snapshot)
        elif kind == "versions" and not meta.get("snapshot") and "/.versions/" not in meta["path"]:
            stem, ext = os.path.splitext(meta["path"])
            folder, _, rest = stem.partition("/")
            stamp = time.strftime("%Y-%m-%d %H-%M-%S", time.localtime(meta.get("saved") or 0))
            meta["path"] = f"{folder}/.versions/{rest} ({stamp}){ext}"
        return meta["path"], meta

    def _twin(self, table: str, column: str, row, src: Path, root: Path) -> Path | None:
        """A file that was moved on the phone is stored once, under two names: keep it that way."""
        if src.stat().st_nlink < 2:
            return None
        r = self.core.db.one(f"SELECT {column} AS rel FROM {table} WHERE {SIZES[table.removeprefix('unpaired_')][0]}=? AND "
                             f"location_id=? AND {column} LIKE ? LIMIT 1",
                             (row[SIZES[table.removeprefix("unpaired_")][0]], row["location_id"], "%" + SEALED))
        return root / r["rel"] if r else None

    # ------------------------------------------------------------- the files that were replaced
    def _remember(self, c, row, rel: str, size: int) -> None:
        for loc in self.core.storage.locations():
            if loc["id"] != row["location_id"]:  # a copy on the mirror drive, or one that was the mirror once
                if self.core.storage.status(loc)["online"] and not (Path(loc["path"]) / row["rel"]).exists():
                    continue
            c.execute("INSERT OR REPLACE INTO leftovers VALUES (?,?,?,?,?)",
                      (loc["id"], row["rel"], row["location_id"], rel, size))

    def _sweep(self) -> None:
        """Deletes what was replaced, once the replacement is safe."""
        core = self.core
        rows = core.db.query("SELECT * FROM leftovers")
        if not rows:
            return
        core.db.flush()
        roots = {s["id"]: Path(s["path"]) for s in core.storage.all_status() if s["online"]}
        known = {l["id"] for l in core.storage.locations()}
        for r in rows:
            if self.stopping:
                return
            here, there = roots.get(r["location_id"]), roots.get(r["new_location"])
            job = core.transcoder.current
            if here and job and job.get("src") == str(here / r["rel_path"]):
                continue  # ffmpeg is reading it; the transcoder wakes us when it is done
            if r["location_id"] in known and (not here or not there):
                continue  # later, when both drives are connected
            try:
                if here and self._replaced(r, here, there):
                    core.storage.root(r["location_id"])
                    old = here / r["rel_path"]
                    old.unlink(missing_ok=True)
                    self._prune(here, old.parent)
            except (OSError, StorageError) as e:
                self.waiting = f"Not everything could be converted: {e}"
                continue
            core.db.execute("DELETE FROM leftovers WHERE location_id=? AND rel_path=? AND new_rel=?",
                            (r["location_id"], r["rel_path"], r["new_rel"]))

    def _replaced(self, r, here: Path, there: Path) -> bool:
        """May the old file be deleted?  On another drive than the main one, its replacement is copied there first."""
        old, new, want = here / r["rel_path"], there / r["new_rel"], disk_size(r["new_rel"], r["size"])
        if not self._tracked(r["new_location"], r["new_rel"]) or self._tracked(r["location_id"], r["rel_path"]):
            return False  # turned on and off again meanwhile
        if not old.exists() or new.stat().st_size != want:
            return False
        if here != there:
            if old.stat().st_size != disk_size(r["rel_path"], r["size"]):
                return False  # not a copy of this file
            copy = here / r["new_rel"]
            if not copy.exists() or copy.stat().st_size != want:
                if shutil.disk_usage(here).free < want + ROOM:
                    raise StorageError(f"there isn't enough free space in {here}")
                if is_sealed(r["new_rel"]):
                    self.core.vault.put_on(r["location_id"], here)
                copy.parent.mkdir(parents=True, exist_ok=True)
                tmp = copy.with_name(copy.name + TMP)
                try:
                    shutil.copy2(new, tmp)
                    if sha256_from_disk(tmp) != sha256_from_disk(new):
                        raise StorageError(f"the drive {here} doesn't store files correctly")
                    os.replace(tmp, copy)
                    sync_folder(copy.parent)
                finally:
                    tmp.unlink(missing_ok=True)
        return True

    @staticmethod
    def _prune(root: Path, folder: Path) -> None:
        """Folder names tell something too: remove the ones that are empty now, but not the phone's own."""
        while folder.parent != root and root in folder.parents:
            try:
                folder.rmdir()
            except OSError:
                return
            folder = folder.parent
