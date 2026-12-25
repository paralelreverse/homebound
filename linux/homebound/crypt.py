"""Optional encryption of the backup drives.  The file format is described in docs/ENCRYPTION.md.

It protects a drive that is lost, stolen or sold.  It doesn't protect against somebody who can use this PC: the key is
kept on the PC (in Proto-link's data folder, not on the backup drives), because phones back up when nobody is there to
type a password.  Each drive carries the same key, locked with the password, so that a drive and the password are enough
to get everything back when the PC is gone (`export`).

AES-256-GCM comes from OpenSSL, which Python itself uses for TLS; Python has no function of its own for it.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import unicodedata
from pathlib import Path

from .storage import SEALED, StorageError, safe_component

MAGIC = b"PLNKENC1"
HEADER = 4096                   # what comes before the content
CHUNK = 256 << 10               # content is encrypted in pieces of this size, so any part can be read by itself
EXTRA = 12 + 16                 # nonce and tag of each piece
_ROOM = HEADER - 48 - EXTRA     # for the encrypted details (name, date...) in the header

KEY_FILE = ".homebound-key.json"
README = "Encrypted backup - READ ME.txt"
MIN_PASSWORD = 10
SCRYPT = {"n": 1 << 17, "r": 8, "p": 1}  # 128 MB and about half a second for each guess

README_TEXT = """This drive holds a phone backup made by Proto-link. It is encrypted: without the password that was
chosen on the PC, nobody can read the files or their names.

To get the files back on any computer with Proto-link:
  Desktop app:   Storage > "Open an encrypted backup"
  Command line:  homebound decrypt "<this folder>" "<folder for the files>"

Proto-link:      https://github.com/paralelreverse/homebound
The file format: docs/ENCRYPTION.md there. Other programs can read it too.

Don't delete this file. The text below is the key, locked with your password. Without it (or its copy in the hidden
file .homebound-key.json) even the right password can't open the backup.

"""


class Locked(StorageError):
    """The key for these files isn't on this PC."""


class WrongPassword(StorageError):
    pass


class Damaged(OSError):
    """The content was changed or can't be complete.  Counts as a read error of the drive."""

    def __init__(self, text: str):
        super().__init__(errno.EIO, text)


# ------------------------------------------------------------------ AES-256-GCM
def _load_openssl():
    if sys.platform == "win32":  # only used for development
        names = [os.path.join(sys.base_prefix, "DLLs", n) for n in ("libcrypto-3.dll", "libcrypto-3-x64.dll")]
    else:
        names = ["libcrypto.so.3", "libcrypto.so.1.1"]
    lib = None
    for name in names:
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    if lib is None:
        found = ctypes.util.find_library("crypto")
        if not found:
            return None
        try:
            lib = ctypes.CDLL(found)
        except OSError:
            return None
    ptr, num, text = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p
    try:
        for name, result, args in (
                ("EVP_CIPHER_CTX_new", ptr, []), ("EVP_CIPHER_CTX_free", None, [ptr]), ("EVP_aes_256_gcm", ptr, []),
                ("EVP_CipherInit_ex", num, [ptr, ptr, ptr, text, text, num]),
                ("EVP_CipherUpdate", num, [ptr, ptr, ctypes.POINTER(num), text, num]),
                ("EVP_CipherFinal_ex", num, [ptr, ptr, ctypes.POINTER(num)]),
                ("EVP_CIPHER_CTX_ctrl", num, [ptr, num, num, ptr])):
            f = getattr(lib, name)
            f.restype, f.argtypes = result, args
    except AttributeError:
        return None
    return lib


_lib = _load_openssl()
_GET_TAG, _SET_TAG = 0x10, 0x11


def available() -> bool:
    return _lib is not None and hasattr(hashlib, "scrypt")


class AesGcm:
    """seal() makes nonce + encrypted data + tag; open() gives the data back, or None if anything was changed.
    Not for several threads at once."""

    def __init__(self, key: bytes):
        if _lib is None:
            raise Locked("Encrypted backups need the OpenSSL library, which this system doesn't have.")
        self._ctx = _lib.EVP_CIPHER_CTX_new()
        self._buf = ctypes.create_string_buffer(0)
        self._check(len(key) == 32 and _lib.EVP_CipherInit_ex(self._ctx, _lib.EVP_aes_256_gcm(), None, key, None, 1))

    @staticmethod
    def _check(ok) -> None:
        if ok != 1 and ok is not True:
            raise RuntimeError("OpenSSL failed to encrypt")

    def __del__(self):
        if getattr(self, "_ctx", None):
            _lib.EVP_CIPHER_CTX_free(self._ctx)
            self._ctx = None

    def _run(self, nonce: bytes, data: bytes, aad: bytes, encrypt: int) -> None:
        n = ctypes.c_int()
        if len(self._buf) < len(data) + 16:
            self._buf = ctypes.create_string_buffer(len(data) + 16)
        self._check(_lib.EVP_CipherInit_ex(self._ctx, None, None, None, nonce, encrypt))
        if aad:
            self._check(_lib.EVP_CipherUpdate(self._ctx, None, ctypes.byref(n), aad, len(aad)))
        if data:
            self._check(_lib.EVP_CipherUpdate(self._ctx, self._buf, ctypes.byref(n), data, len(data)))
            self._check(n.value == len(data))

    def seal(self, data: bytes, aad: bytes = b"") -> bytes:
        return self._seal(secrets.token_bytes(12), data, aad)

    def _seal(self, nonce: bytes, data: bytes, aad: bytes) -> bytes:
        self._run(nonce, data, aad, 1)
        tag, n = ctypes.create_string_buffer(16), ctypes.c_int()
        self._check(_lib.EVP_CipherFinal_ex(self._ctx, ctypes.create_string_buffer(16), ctypes.byref(n)))
        self._check(_lib.EVP_CIPHER_CTX_ctrl(self._ctx, _GET_TAG, 16, tag))
        return nonce + ctypes.string_at(self._buf, len(data)) + tag.raw

    def open(self, blob: bytes, aad: bytes = b"") -> bytes | None:
        if len(blob) < EXTRA:
            return None
        nonce, data, tag = blob[:12], blob[12:-16], ctypes.create_string_buffer(blob[-16:], 16)
        self._run(nonce, data, aad, 0)
        n = ctypes.c_int()
        self._check(_lib.EVP_CIPHER_CTX_ctrl(self._ctx, _SET_TAG, 16, tag))
        if _lib.EVP_CipherFinal_ex(self._ctx, ctypes.create_string_buffer(16), ctypes.byref(n)) != 1:
            return None
        return ctypes.string_at(self._buf, len(data))


def _derive(key: bytes, what: bytes, more: bytes = b"") -> bytes:
    return hmac.new(key, what + more, hashlib.sha256).digest()


# ------------------------------------------------------------------ encrypted files
def is_sealed(name) -> bool:
    return str(name).endswith(SEALED)


def disk_size(name, size: int) -> int:
    """How large a backed-up file of `size` bytes is on the drive."""
    return HEADER + size + EXTRA * max(1, -(-size // CHUNK)) if is_sealed(name) else size


def _content_size(on_disk: int) -> int:
    body = on_disk - HEADER
    return max(0, body - EXTRA * max(1, -(-body // (CHUNK + EXTRA))))


def written(path: Path, size: int) -> int:
    """How much of an unfinished encrypted file (`size` when finished) is there.  Only whole pieces count."""
    on_disk = path.stat().st_size
    if on_disk == disk_size(SEALED, size):
        return size
    return min(max(0, on_disk - HEADER) // (CHUNK + EXTRA) * CHUNK, max(0, size - 1) // CHUNK * CHUNK)


def _aad(index: int, last: bool) -> bytes:
    return index.to_bytes(8, "big") + (b"\1" if last else b"\0")


class SealedReader:
    """Reads the content of an encrypted file like an ordinary file opened with "rb"."""

    def __init__(self, path: Path, key_of, details: bool = True):
        self._f = open(path, "rb", buffering=0)
        try:
            head = self._f.read(HEADER)
            if len(head) < HEADER or head[:8] != MAGIC:
                raise Damaged("not an encrypted backup file, or damaged")
            self.key_id, self.file_id = head[8:16], head[16:48]
            key = key_of(self.key_id)
            self.size = _content_size(os.fstat(self._f.fileno()).st_size)
            self.meta = {}
            if details:
                raw = AesGcm(_derive(key, b"header", self.file_id)).open(head[48:], head[:48])
                if raw is None:
                    raise Damaged("the details of the file are damaged")
                self.meta = json.loads(raw)
            self._aes = AesGcm(_derive(key, b"content", self.file_id))
        except BaseException:
            self._f.close()
            raise
        self._last = max(0, (self.size - 1) // CHUNK)
        self._pos, self._index, self._piece = 0, -1, b""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._f.close()

    def fileno(self) -> int:
        return self._f.fileno()

    def tell(self) -> int:
        return self._pos

    def seek(self, pos: int) -> int:
        self._pos = pos
        return pos

    def _load(self, index: int) -> None:
        self._f.seek(HEADER + index * (CHUNK + EXTRA))
        blob = b""
        while len(blob) < CHUNK + EXTRA and (more := self._f.read(CHUNK + EXTRA - len(blob))):
            blob += more
        piece = self._aes.open(blob, _aad(index, index == self._last))
        if piece is None:
            raise Damaged("the encrypted file is damaged")
        self._index, self._piece = index, piece

    def read(self, n: int = -1) -> bytes:
        if self.size == 0 and self._index < 0:
            self._load(0)  # an empty file is checked too
        end = self.size if n is None or n < 0 else min(self.size, self._pos + n)
        out = []
        while self._pos < end:
            index, start = divmod(self._pos, CHUNK)
            if index != self._index:
                self._load(index)
            part = self._piece[start:start + end - self._pos]
            out.append(part)
            self._pos += len(part)
        return out[0] if len(out) == 1 else b"".join(out)


class SealedWriter:
    """Writes `size` bytes of content into `f`, an encrypted file made by Vault.create."""

    def __init__(self, f, key: bytes, file_id: bytes, size: int, tail: bytes = b""):
        self.size, self._f, self._buf = size, f, bytearray(tail)
        self._aes = AesGcm(_derive(key, b"content", file_id))
        self.whole = written(Path(f.name), size)  # content that is on the drive
        self._complete = f.seek(0, os.SEEK_END) == disk_size(SEALED, size)
        if not self._complete:  # a piece that was cut off is written again
            f.seek(HEADER + self.whole // CHUNK * (CHUNK + EXTRA))
            f.truncate()

    @property
    def tail(self) -> bytes:
        return bytes(self._buf)

    def write(self, data: bytes) -> None:
        self._buf += data
        while len(self._buf) >= CHUNK or self._buf and self.whole + len(self._buf) == self.size:
            piece = bytes(self._buf[:CHUNK])
            del self._buf[:CHUNK]
            self._f.write(self._aes.seal(piece, _aad(self.whole // CHUNK, self.whole + len(piece) == self.size)))
            self.whole += len(piece)

    def finish(self) -> None:
        if self.size == 0 and not self._complete:
            self._f.write(self._aes.seal(b"", _aad(0, True)))
            self._complete = True
        elif self.whole != self.size:
            raise Damaged("the file is not complete")


# ------------------------------------------------------------------ the password
def _password_key(password: str, entry: dict) -> bytes:
    n, r, p = int(entry["n"]), int(entry["r"]), int(entry["p"])
    if entry["kdf"] != "scrypt" or not (1 < n <= 1 << 20 and 1 <= r <= 16 and 1 <= p <= 16):
        raise ValueError("unknown kind of key")
    return hashlib.scrypt(unicodedata.normalize("NFC", password).encode(), salt=base64.b64decode(entry["salt"]),
                          n=n, r=r, p=p, maxmem=256 * n * r, dklen=32)


def lock_key(key_id: bytes, key: bytes, password: str) -> dict:
    entry = {"id": key_id.hex(), "kdf": "scrypt", **SCRYPT, "salt": base64.b64encode(secrets.token_bytes(16)).decode()}
    entry["key"] = base64.b64encode(AesGcm(_password_key(password, entry)).seal(key, b"key" + key_id)).decode()
    return entry


def unlock_key(entry: dict, password: str) -> tuple[bytes, bytes] | None:
    """(id, key), or None if the password is wrong."""
    try:
        key_id = bytes.fromhex(entry["id"])
        key = AesGcm(_password_key(password, entry)).open(base64.b64decode(entry["key"]), b"key" + key_id)
    except (KeyError, TypeError, ValueError):
        return None
    return (key_id, key) if key else None


def _read_keys(file: Path) -> list[dict] | None:
    """The locked keys in one of the two files on a drive.  None: there is no usable file."""
    try:
        text = file.read_text(encoding="utf-8")
        keys = json.loads(text[text.index("{"):])["keys"]
        return [k for k in keys if isinstance(k, dict) and "id" in k]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def keys_on(root: Path) -> list[dict]:
    keys = {}
    for name in (README, KEY_FILE):  # the hidden file counts when they differ
        for k in _read_keys(root / name) or []:
            keys[k["id"]] = k
    return list(keys.values())


def _write_safely(file: Path, text: str, mode: int = 0o644) -> None:
    tmp = file.with_name(file.name + ".new")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, file)
    sync_folder(file.parent)


def sync_folder(folder: Path) -> None:
    """Make sure that a renamed file is still there under its new name after a power cut."""
    if os.name != "posix":
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError:
        pass  # some file systems can't
    finally:
        os.close(fd)


# ------------------------------------------------------------------ this PC's key
class Vault:
    def __init__(self, core):
        self.core = core
        self.file = core.paths.data_dir / "backup-key.json"
        self._guard = threading.RLock()
        self._mtime = None
        self._id = self._key = self._entry = None
        self._on_drives: set[str] = set()
        self.reload()

    # -------------------------------------------------------- state
    def reload(self) -> None:
        """Also called when the command line changed something."""
        with self._guard:
            try:
                mtime = self.file.stat().st_mtime_ns
            except OSError:
                mtime = None
            if mtime == self._mtime:
                return
            self._mtime, self._on_drives = mtime, set()
            self._id = self._key = self._entry = None
            try:
                d = json.loads(self.file.read_text(encoding="utf-8"))
                key = base64.b64decode(d["key"])
                if len(key) == 32:
                    self._id, self._key, self._entry = bytes.fromhex(d["id"]), key, d["locked"]
            except (OSError, ValueError, KeyError, TypeError):
                pass

    @property
    def on(self) -> bool:
        """The user wants encrypted backups."""
        return bool(self.core.config.get("encrypt"))

    @property
    def ready(self) -> bool:
        return self._key is not None

    def seal_new(self) -> bool:
        """Is a new file to be encrypted?  Never stores one unencrypted because the key is missing."""
        if not self.on:
            return False
        if not self.ready:
            raise Locked("The backup is encrypted, and this PC doesn't have the key. "
                         "Enter the password in Proto-link under Storage.")
        return True

    def key_of(self, key_id: bytes) -> bytes:
        if key_id != self._id or not self._key:
            raise Locked("The encrypted backup is locked. Enter its password on the PC, under Storage.")
        return self._key

    # -------------------------------------------------------- password
    def _save(self, key_id: bytes, key: bytes, password: str) -> None:
        entry = lock_key(key_id, key, password)
        _write_safely(self.file, json.dumps({"id": key_id.hex(), "key": base64.b64encode(key).decode(),
                                             "locked": entry}), 0o600)
        self.reload()
        self.put_on_drives()

    @staticmethod
    def _check_new(password: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise StorageError(f"The password must have at least {MIN_PASSWORD} characters. Several words are fine.")

    def _roots(self) -> list[tuple[str, Path]]:
        return [(s["id"], Path(s["path"])) for s in self.core.storage.all_status() if s["online"]]

    def _find_key(self, password: str) -> tuple[bytes, bytes] | None:
        """The key that this PC's files need, from the drives."""
        needed = self._needed_key()
        tried = set()
        for _loc, root in self._roots():
            for entry in keys_on(root):
                mark = json.dumps(entry, sort_keys=True)
                if mark in tried or needed and entry["id"] != needed.hex():
                    continue
                tried.add(mark)
                if found := unlock_key(entry, password):
                    return found
        return None

    def _sealed_rows(self):
        for table, column in self.core.db.STORED:
            yield from self.core.db.query(f"SELECT location_id, {column} AS rel FROM {table} WHERE {column} LIKE ? LIMIT 20",
                                          ("%" + SEALED,))

    def _needed_key(self) -> bytes | None:
        """The key of a file that this PC knows."""
        for r in self._sealed_rows():
            try:
                with open(self.core.storage.abs_path(r["location_id"], r["rel"]), "rb") as f:
                    head = f.read(16)
                if head[:8] == MAGIC and len(head) == 16:
                    return head[8:]
            except (OSError, StorageError):
                continue
        return None

    def turn_on(self, password: str) -> str:
        """Returns "new", or "continued" when a drive already had encrypted backups with this password."""
        if not available():
            raise StorageError("Encrypted backups need the OpenSSL library, which this system doesn't have.")
        with self._guard:
            self.reload()
            if self.ready:
                self._check_new(password)
                found, how = (self._id, self._key), "new"
            else:
                found, how = self._find_key(password), "continued"
                if not found:
                    if next(self._sealed_rows(), None):
                        raise WrongPassword("This password doesn't open the encrypted backups on the connected drives.")
                    self._check_new(password)
                    found, how = (secrets.token_bytes(8), secrets.token_bytes(32)), "new"
            self._save(*found, password)
            self.core.config.update(lambda d: d.update(encrypt=True))
            self.put_on_drives()
        self.core.events.log("Encryption of the backup was turned on")
        return how

    def unlock(self, password: str) -> None:
        """The key isn't on this PC (any more): take it from a drive."""
        with self._guard:
            found = self._find_key(password)
            if not found:
                raise WrongPassword("This password doesn't open the encrypted backups on the connected drives.")
            self._save(*found, password)
        self.core.events.log("The encrypted backup was unlocked with the password")

    def turn_off(self) -> None:
        self.core.config.update(lambda d: d.update(encrypt=False))
        self.core.events.log("Encryption of the backup was turned off")

    def change_password(self, password: str) -> None:
        """The key stays the same, so nothing has to be encrypted again."""
        with self._guard:
            if not self.ready:
                raise Locked("Unlock the backup with its current password first.")
            self._check_new(password)
            self._save(self._id, self._key, password)
        self.core.events.log("The password of the encrypted backup was changed")

    # -------------------------------------------------------- the locked key on the drives
    def put_on(self, loc_id: str, root: Path) -> None:
        """No encrypted file may be on a drive that doesn't have the key (locked with the password) as well."""
        with self._guard:
            if not self.ready or loc_id in self._on_drives:
                return
            text = None
            for name in (KEY_FILE, README):
                old = _read_keys(root / name)
                if old is not None and self._entry in old:
                    continue
                if old is None and (root / name).exists():
                    os.replace(root / name, root / (name + ".damaged"))
                text = text or json.dumps({"format": 1, "keys": [k for k in keys_on(root) if k["id"] != self._entry["id"]]
                                           + [self._entry]}, indent=1)
                _write_safely(root / name, (README_TEXT if name == README else "") + text + "\n")
            self._on_drives.add(loc_id)

    def put_on_drives(self, again: bool = True) -> None:
        if again:
            self._on_drives = set()
        for loc_id, root in self._roots() if self.ready and (self.on or next(self._sealed_rows(), None)) else []:
            try:
                self.put_on(loc_id, root)
            except OSError as e:
                self.core.events.log(f"Can't save the locked key on {root}: {e}", "error")

    # -------------------------------------------------------- files
    def sealed_name(self, rel: str) -> str:
        """Where a file is stored when encrypted.  The name shows nothing, but is the same each time."""
        if not self._key:
            raise Locked("This PC doesn't have the key of the encrypted backup.")
        name = _derive(_derive(self._key, b"names"), rel.encode("utf-8", "surrogatepass")).hex()[:32]
        return f"{rel.partition('/')[0]}/Encrypted/{name[:2]}/{name}{SEALED}"

    def open(self, path: Path, sealed: bool | None = None):
        """A backed-up file for reading, encrypted or not."""
        if is_sealed(path) if sealed is None else sealed:
            return SealedReader(path, self.key_of)
        return open(path, "rb", buffering=0)

    def _header(self, file_id: bytes, meta: dict) -> bytes:
        head = MAGIC + self._id + file_id
        raw = json.dumps(meta, ensure_ascii=False).encode("utf-8", "replace")
        if len(raw) > _ROOM:  # an extremely long path: keep the device folder and the name
            first, _, rest = meta["path"].partition("/")
            raw = json.dumps({**meta, "path": f"{first}/{rest.rpartition('/')[2]}"}, ensure_ascii=False).encode("utf-8", "replace")
        return head + AesGcm(_derive(self._key, b"header", file_id)).seal(raw.ljust(_ROOM), head)

    def create(self, path: Path, size: int, meta: dict) -> None:
        """An encrypted file without content yet."""
        if not self._key:
            raise Locked("This PC doesn't have the key of the encrypted backup.")
        with open(path, "wb") as f:
            f.write(self._header(secrets.token_bytes(32), meta))
        if size == 0:  # nothing will be written later
            with self.append(path, 0) as w:
                w.finish()

    def append(self, path: Path, size: int, tail: bytes = b"") -> "_Append":
        return _Append(self, path, size, tail)

    def set_meta(self, path: Path, meta: dict) -> None:
        """New details for a file whose content stays."""
        with open(path, "r+b") as f:
            head = f.read(48)
            self.key_of(head[8:16])
            f.seek(0)
            f.write(self._header(head[16:48], meta))
            f.flush()
            os.fsync(f.fileno())

    def meta(self, path: Path) -> dict:
        with SealedReader(path, self.key_of) as f:
            return f.meta

    def copy(self, src: Path, dst: Path, size: int, meta: dict | None, go_on=lambda: True,
             src_sealed: bool | None = None) -> str:
        """Copies a backed-up file: encrypted if there is `meta`, otherwise readable.  Returns the SHA-256 of the content."""
        h = hashlib.sha256()

        def work(write):
            with self.open(src, src_sealed) as i:
                while b := i.read(1 << 20):
                    if not go_on():
                        raise InterruptedError("stopped")
                    h.update(b)
                    write(b)
        if meta is None:
            with open(dst, "wb") as o:
                work(o.write)
                o.flush()
                os.fsync(o.fileno())
        else:
            self.create(dst, size, meta)
            if size:
                with self.append(dst, size) as w:
                    work(w.write)
                    w.finish()
            else:
                work(lambda b: None)
            self.set_meta(dst, {**meta, "size": size, "sha256": h.hexdigest()})  # also waits for the drive
        return h.hexdigest()

    # -------------------------------------------------------- for the user
    def status(self) -> dict:
        counts = self.core.sealer.counts()
        return {"available": available(), "on": self.on, "locked": not self.ready and (self.on or bool(counts["sealed"])),
                **counts, "summary": self.summary(counts)}

    def summary(self, counts: dict | None = None) -> str:
        c = counts or self.core.sealer.counts()
        total, sealed = c["total"], c["sealed"]
        if not available():
            return "Not available: this system has no OpenSSL library"
        if not self.ready and (self.on or sealed):
            return "Locked: this PC doesn't have the key. Enter the password"
        left = total - sealed if self.on else sealed
        if not left:
            if self.on:
                return "On" + (f": all {total:,} files are encrypted" if total else "")
            return "Off: whoever has the drive can read the backup"
        text = f"Encrypting… {sealed:,} of {total:,} files" if self.on else f"Turning off… {sealed:,} files are still encrypted"
        return text + (f". {c['waiting']}" if c["waiting"] else "")


class _Append:
    """`with vault.append(...) as w`: goes on writing where an encrypted file ends."""

    def __init__(self, vault: Vault, path: Path, size: int, tail: bytes):
        self.f = open(path, "r+b", buffering=0)
        try:
            head = self.f.read(48)
            if head[:8] != MAGIC:
                raise Damaged("not an encrypted backup file, or damaged")
            self.w = SealedWriter(self.f, vault.key_of(head[8:16]), head[16:48], size, tail)
        except BaseException:
            self.f.close()
            raise

    def __enter__(self) -> SealedWriter:
        return self.w

    def __exit__(self, *_):
        self.f.close()


# ------------------------------------------------------------------ getting everything back without the PC
def find_backup(folder: Path) -> tuple[Path, list[dict]]:
    """The user may have chosen the drive, the backup folder on it, or a phone's folder in there."""
    folder = folder.expanduser().resolve()
    for root in (folder, *list(folder.parents)[:4]):
        if keys := keys_on(root):
            return root, keys
    try:
        for root in sorted(p for p in folder.iterdir() if p.is_dir()):
            if keys := keys_on(root):
                return root, keys
    except OSError:
        pass
    raise StorageError(f"No encrypted Proto-link backup was found in {folder}. Choose the folder that contains "
                       f"“{README}”.")


def export(folder: Path, dest: Path, password: str, progress=lambda done, total, name: None, go_on=lambda: True) -> dict:
    """Decrypts a backup drive into `dest`, with the original names.  Needs only the drive and the password, and changes
    nothing on the drive.  Started again, it goes on where it stopped."""
    if not available():
        raise StorageError("Encrypted backups need the OpenSSL library, which this system doesn't have.")
    root, entries = find_backup(Path(folder))
    keys = dict(found for e in entries if (found := unlock_key(e, password)))
    if not keys:
        raise WrongPassword("This is not the password of this backup.")
    dest = Path(dest).expanduser().resolve()
    if dest == root or root in dest.parents:
        raise StorageError("Choose a folder outside of the backup for the files.")

    def key_of(key_id):
        if key_id not in keys:
            raise Locked("made with another password")
        return keys[key_id]

    result = {"files": 0, "bytes": 0, "there": 0, "failed": [], "other_password": 0, "plain": 0, "folder": str(dest)}
    found: dict[str, list[tuple]] = {}
    seen = set()
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in (".incoming", ".damaged"))
        for name in sorted(names):
            path = Path(base) / name
            if not is_sealed(name):
                result["plain"] += Path(base) != root and not name.endswith((".homebound-tmp", ".homebound-new"))
                continue
            if not go_on():
                return result
            try:
                with SealedReader(path, key_of) as f:
                    meta, file_id, size = f.meta, f.file_id, f.size
            except Locked:
                result["other_password"] += 1
                continue
            except (OSError, ValueError) as e:
                result["failed"].append(f"{name}: {e}")
                continue
            if file_id in seen or "/.transcoded/" in meta["path"]:  # the same file again, or the small copy of a video
                continue
            seen.add(file_id)
            found.setdefault(meta["path"], []).append((float(meta.get("saved") or 0), str(path), size, meta))
    jobs = []
    for rel, versions in found.items():
        versions.sort(key=lambda v: v[0], reverse=True)
        parts = [safe_component(p) for p in rel.split("/") if p]
        for i, (saved, path, size, meta) in enumerate(versions):
            to = list(parts)
            if i:  # an older version of a file that changed on the phone
                stem, ext = os.path.splitext(to[-1])
                to[1:] = [".versions", *to[1:-1], f"{stem} ({time.strftime('%Y-%m-%d %H-%M-%S', time.localtime(saved))}){ext}"]
            jobs.append((Path(path), dest.joinpath(*to), size, meta))
    total, done = sum(j[2] for j in jobs), 0
    dest.mkdir(parents=True, exist_ok=True)
    there = [j for j in jobs if _same(j[1], j)]
    need = total - sum(j[2] for j in there)
    if shutil.disk_usage(dest).free < need + (100 << 20):
        raise StorageError(f"There isn't enough free space in {dest}: {need / 1e9:.1f} GB are needed.")
    for job in jobs:
        path, to, size, meta = job
        if not go_on():
            break
        progress(done, total, to.name)
        done += size
        if _same(to, job):
            result["there"] += 1
            continue
        try:
            to.parent.mkdir(parents=True, exist_ok=True)
            stem, i = to, 2
            while to.exists():  # something else has this name: leave it alone
                to, i = stem.with_name(f"{stem.stem} ({i}){stem.suffix}"), i + 1
            part = to.with_name(to.name + ".part")
            h = hashlib.sha256()
            try:
                with SealedReader(path, key_of) as f, open(part, "wb") as o:
                    while b := f.read(1 << 20):
                        if not go_on():
                            raise InterruptedError("stopped")
                        h.update(b)
                        o.write(b)
                if meta.get("sha256") and h.hexdigest() != meta["sha256"]:
                    raise Damaged("the content isn't what the phone sent")
                os.replace(part, to)
            finally:
                part.unlink(missing_ok=True)
            if meta.get("mtime") is not None:
                os.utime(to, (meta["mtime"], meta["mtime"]))
        except InterruptedError:
            break
        except OSError as e:
            result["failed"].append(f"{meta['path']}: {e.strerror or e}")
            continue
        result["files"] += 1
        result["bytes"] += size
    progress(done, total, "")
    return result


def _same(to: Path, job) -> bool:
    try:
        st = to.stat()
    except OSError:
        return False
    return st.st_size == job[2] and abs(st.st_mtime - float(job[3].get("mtime") or 0)) < 2


def export_summary(r: dict) -> str:
    n = r["files"] + r["there"]
    out = [f"{n:,} file{'' if n == 1 else 's'} in {r['folder']}" + (f" ({r['there']:,} were there already)" if r["there"] else "")]
    if r["failed"]:
        out.append(f"{len(r['failed']):,} couldn't be read: " + "; ".join(r["failed"][:5]) + ("…" if len(r["failed"]) > 5 else ""))
    if r["other_password"]:
        out.append(f"{r['other_password']:,} files need another password.")
    if r["plain"]:
        out.append(f"{r['plain']:,} files on the drive aren't encrypted. Copy those yourself.")
    return "\n".join(out)
