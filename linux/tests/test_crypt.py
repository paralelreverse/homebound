"""Encrypted backups: nothing readable on the drives, everything still works, and the drive and the password alone are
enough to get it all back.  Runs the real server.

    python -m unittest tests/test_crypt.py -v      (from the linux/ folder)
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_e2e  # noqa: E402
from homebound import cli, crypt, seal  # noqa: E402
from homebound.core import HomeboundCore  # noqa: E402
from homebound.crypt import CHUNK, HEADER, AesGcm, Damaged, WrongPassword  # noqa: E402
from homebound.storage import MARKER, SEALED, StorageError  # noqa: E402
from test_link import LivePhone  # noqa: E402

PASSWORD = "drei gelbe Fische äöü"
crypt.SCRYPT.update(n=1 << 12)  # the real strength is tested once, in Format


def files_in(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file())


class Format(unittest.TestCase):
    """The building blocks, without a server."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="homebound-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.core = HomeboundCore(self.tmp / "home")
        self.addCleanup(self.core.db.close)
        (self.tmp / "drive").mkdir()
        self.core.storage.add_location(str(self.tmp / "drive"))
        self.vault = self.core.vault
        self.vault.turn_on(PASSWORD)
        self.meta = {"path": "Phone/Photos/a.jpg", "mtime": 5, "saved": 7}

    def sealed(self, data: bytes, name="x") -> Path:
        (self.tmp / "plain").write_bytes(data)
        path = self.tmp / (name + SEALED)
        self.assertEqual(self.vault.copy(self.tmp / "plain", path, len(data), self.meta), hashlib.sha256(data).hexdigest())
        return path

    def test_known_answer(self):
        """Test case 16 of the AES-GCM specification, so other programs can read the files."""
        h = bytes.fromhex
        aes = AesGcm(h("feffe9928665731c6d6a8f9467308308" * 2))
        plain = h("d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a721c3c0c95956809532fcf0e2449a6b525"
                  "b16aedf5aa0de657ba637b39")
        blob = h("cafebabefacedbaddecaf888" "522dc1f099567d07f47f37a32a84427d643a8cdcbfe5c0c97598a2bd2555d1aa8cb08e48"
                 "590dbb3da7b08b1056828838c5f61e6393ba7a0abcc9f662" "76fc6ece0f4e1768cddf8853bb2d551b")
        aad = h("feedfacedeadbeeffeedfacedeadbeefabaddad2")
        self.assertEqual(aes._seal(blob[:12], plain, aad), blob)
        self.assertEqual(aes.open(blob, aad), plain)
        self.assertIsNone(aes.open(blob, aad + b"x"))
        self.assertIsNone(aes.open(blob[:-1] + b"\0", aad))

    def test_all_sizes_and_any_part(self):
        for size in (0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 2 * CHUNK, 3 * CHUNK + 12345):
            data = os.urandom(size)
            path = self.sealed(data)
            self.assertEqual(path.stat().st_size, crypt.disk_size(path, size), size)
            self.assertEqual(crypt.written(path, size), size)
            with self.vault.open(path) as f:
                self.assertEqual((f.size, f.read(), f.read()), (size, data, b""))
                for start, n in ((0, 10), (CHUNK - 5, 10), (size // 2, CHUNK), (max(0, size - 3), 100), (size + 5, 5)):
                    f.seek(start)
                    self.assertEqual(f.read(n), data[start:start + n], (size, start, n))
            self.assertEqual(self.vault.meta(path), {**self.meta, "size": size, "sha256": hashlib.sha256(data).hexdigest()})

    def test_every_change_is_noticed(self):
        data = os.urandom(2 * CHUNK + 1000)
        path = self.sealed(data)
        good, piece = path.read_bytes(), CHUNK + 28

        def broken(blob):
            path.write_bytes(blob)
            with self.assertRaises(Damaged):
                with self.vault.open(path) as f:
                    f.read()
        for at in (0, 20, 50, 70, HEADER - 1, HEADER, HEADER + 100, HEADER + piece + 5, len(good) - 1):  # one flipped bit
            blob = bytearray(good)
            blob[at] ^= 1
            if 8 <= at < 16:
                continue
            broken(bytes(blob))
        broken(good[:-1])
        broken(good[:HEADER + 2 * piece])  # the last piece is missing
        broken(good[:HEADER + piece])
        broken(good[:100])
        broken(good[:HEADER] + good[HEADER + piece:HEADER + 2 * piece] + good[HEADER:HEADER + piece] + good[HEADER + 2 * piece:])
        other = self.sealed(os.urandom(2 * CHUNK + 1000), "y").read_bytes()
        broken(good[:HEADER] + other[HEADER:HEADER + piece] + good[HEADER + piece:])  # a piece of another file
        broken(other[:HEADER] + good[HEADER:])

    def test_password_and_key(self):
        entry = self.vault._entry
        self.assertEqual(crypt.unlock_key(entry, PASSWORD), (self.vault._id, self.vault._key))
        import unicodedata  # the same letters can be stored in two ways, depending on the keyboard
        self.assertTrue(crypt.unlock_key(entry, unicodedata.normalize("NFD", PASSWORD)))
        for wrong in ("", PASSWORD + " ", PASSWORD.upper()):
            self.assertIsNone(crypt.unlock_key(entry, wrong))
        self.assertIsNone(crypt.unlock_key({**entry, "n": 1 << 40}, PASSWORD))  # a manipulated drive can't fill the memory
        self.assertNotIn(self.vault._key.hex(), (self.tmp / "drive" / crypt.README).read_text())
        with mock.patch.dict(crypt.SCRYPT, {"n": 1 << 17}):
            self.assertTrue(crypt.unlock_key(crypt.lock_key(b"12345678", b"k" * 32, PASSWORD), PASSWORD))
        if os.name == "posix":
            self.assertEqual(self.vault.file.stat().st_mode & 0o777, 0o600)
        for short in ("", "123456789"):
            with self.assertRaises(StorageError):
                self.vault.change_password(short)

    def test_other_openssl_reads_a_file(self):
        """The recipe in docs/ENCRYPTION.md, followed by an independent AES."""
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError:
            self.skipTest("needs the cryptography package")
        import base64
        import hmac
        data = os.urandom(CHUNK + 5000)
        blob = self.sealed(data).read_bytes()
        e = json.loads((self.tmp / "drive" / crypt.KEY_FILE).read_text())["keys"][0]
        kek = hashlib.scrypt(PASSWORD.encode(), salt=base64.b64decode(e["salt"]), n=e["n"], r=e["r"], p=e["p"], dklen=32)
        locked = base64.b64decode(e["key"])
        key = AESGCM(kek).decrypt(locked[:12], locked[12:], b"key" + bytes.fromhex(e["id"]))

        def sub(what):
            return AESGCM(hmac.digest(key, what + blob[16:48], "sha256"))
        self.assertEqual(json.loads(sub(b"header").decrypt(blob[48:60], blob[60:4096], blob[:48]))["path"], self.meta["path"])
        one, two = blob[4096:4096 + CHUNK + 28], blob[4096 + CHUNK + 28:]
        self.assertEqual(sub(b"content").decrypt(one[:12], one[12:], bytes(8) + b"\0")
                         + sub(b"content").decrypt(two[:12], two[12:], bytes(7) + b"\1\1"), data)

    def test_very_long_path(self):
        self.meta["path"] = "Phone/" + "ordner/" * 700 + "ü.jpg"
        self.assertEqual(self.vault.meta(self.sealed(b"x"))["path"], "Phone/ü.jpg")


class Server:
    """What the tests with the whole server share."""
    n = 0

    @classmethod
    def setUpClass(cls):
        test_e2e.EndToEnd.setUpClass.__func__(cls)
        cls.loc3 = cls.core.storage.add_location(str(cls.hdd3), "Mirror")["id"]

    tearDownClass = classmethod(test_e2e.EndToEnd.tearDownClass.__func__)

    def setUp(self):
        self.vault = self.core.vault
        self.drives = (self.hdd1, self.hdd2, self.hdd3)

    def tearDown(self):
        self.core.config.update(lambda d: d.update(mirror_location=None))

    def switch(self, on: bool) -> None:
        self.vault.turn_on(PASSWORD) if on else self.vault.turn_off()
        self.converted(on)

    def converted(self, on: bool) -> None:
        def done():
            self.core.sealer.forget_counts()
            c = self.core.sealer.counts()
            return c["sealed"] == (c["total"] if on else 0) and not self.core.db.query("SELECT 1 FROM leftovers")
        self.wait(done, "not converted: " + str(self.vault.status()))

    def wait(self, what, text="that never happened"):
        for _ in range(300):
            if what():
                return
            time.sleep(0.05)
        self.fail(text)

    def name(self, folder="DCIM", ext="jpg"):
        type(self).n += 1
        return f"primary/{folder}/{self._testMethodName}_{self.n}.{ext}"

    def row(self, path):
        return self.core.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (self.device_id, path))

    def file(self, path, drive=None) -> Path:
        r = self.row(path)
        return (drive or Path(self.core.storage.location(r["location_id"])["path"])) / r["rel_path"]

    def restore(self, path, start=0, **q):
        query = test_e2e.urllib.parse.urlencode({"path": path, **q})
        st, data, _ = self.phone.call("GET", f"/api/v1/restore/{self.device_id}/file?{query}",
                                      headers={"Range": f"bytes={start}-"} if start else None)
        return st, data

    def session(self, start=True):
        st, r, _ = self.phone.call("POST", "/api/v1/session/" + ("start" if start else "finish"),
                                   {"replace_videos": True} if start else {"status": "ok", "stats": {}})
        self.assertEqual(st, 200, r)

    def full_check(self):
        self.core.checker.check_now()
        self.wait(lambda: not self.core.checker.status()["forced"])
        return self.core.checker.status()

    def nothing_readable(self, *secret: bytes):
        """No content, file name or folder name of the phone is on any drive."""
        self.assertTrue(all(len(s) >= 6 for s in secret), "encrypted data contains shorter ones by chance")
        for d in self.drives:
            for f in files_in(d):
                if f.parent == d:
                    self.assertIn(f.name, (MARKER, crypt.README, crypt.KEY_FILE))
                    continue
                self.assertTrue(f.name.endswith(SEALED), f)
                self.assertRegex(f.relative_to(d).as_posix(),
                                 r"^Test_ Pixel_9_/((\.versions/|\.damaged/)?Encrypted/../[0-9a-f]{32}( \([-\d ]+\))?|\.incoming/[\w-]+)\.protolink$")
                blob = f.read_bytes()
                for s in secret:
                    self.assertNotIn(s, blob, f)

    def devdir(self):
        return self.hdd1 / "Test_ Pixel_9_"


class NewFiles(Server, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)

    def test_01_upload_restore_and_resume(self):
        path, data = self.name(), b"SECRET" * 200_000
        r, sha = self.phone.upload(path, "photos", data, split=700_001)  # the connection breaks at an odd place
        self.assertEqual(r["status"], "stored")
        self.nothing_readable(b"SECRETSECRET", b"/DCIM/", b"Pixel 9")
        self.assertEqual(self.restore(path), (200, data))
        self.assertEqual(self.restore(path, start=555_555), (206, data[555_555:]))
        self.assertEqual(self.restore(path, verify=1), (200, data))
        self.assertEqual(self.phone.upload(path, "photos", data)[0], "have")
        self.assertEqual(self.phone.upload(self.name(), "photos", b"")[0]["status"], "stored")
        self.assertEqual(self.full_check()["bad"], 0)

    def test_02_server_restarted_during_an_upload(self):
        """The end that waited in memory is lost: the PC says how much it has, and the phone goes on from there."""
        path, data = self.name(), os.urandom(3 * CHUNK + 777)
        sha = hashlib.sha256(data).hexdigest()
        announce = {"path": path, "category": "photos", "size": len(data), "mtime": 1, "sha256": sha}
        up = self.phone.call("POST", "/api/v1/uploads", announce)[1]
        for cut in (CHUNK + 100, 2 * CHUNK, 3 * CHUNK + 1):
            at = self.phone.call("POST", "/api/v1/uploads", announce)[1]["offset"]
            r = self.phone.call("PUT", f"/api/v1/uploads/{up['id']}", raw=data[at:cut], headers={"X-Upload-Offset": str(at)})[1]
            self.assertEqual(r["offset"], cut)
            self.core._tails.clear()
            self.core._hashers.clear()
            part = next(self.hdd1.glob("*/.incoming/*"))
            with open(part, "ab") as f:
                f.write(b"half a piece")  # ... and the power went away while writing
            self.assertEqual(self.phone.call("GET", f"/api/v1/uploads/{up['id']}")[1]["offset"], cut // CHUNK * CHUNK)
        at = cut // CHUNK * CHUNK
        r = self.phone.call("PUT", f"/api/v1/uploads/{up['id']}", raw=data[at:], headers={"X-Upload-Offset": str(at)})[1]
        self.assertEqual(r["offset"], len(data))
        self.assertEqual(self.phone.call("POST", f"/api/v1/uploads/{up['id']}/complete", {})[0], 200)
        self.assertEqual(self.restore(path), (200, data))

    @unittest.skipIf(os.name == "nt", "Windows doesn't wake a thread that waits for data")
    def test_02_lost_connection(self):
        path, data, sent = self.name(), os.urandom(7 * CHUNK + 7), 5 * CHUNK + 99
        announce, uid, old = test_e2e.lost_connection(self.phone, path, "photos", data, sent)
        at = self.phone.call("POST", "/api/v1/uploads", announce)[1]["offset"]
        self.assertIn(at, range(sent - (1 << 20), sent + 1))
        self.assertGreater(at, 0)
        self.phone.call("PUT", f"/api/v1/uploads/{uid}", raw=data[at:], headers={"X-Upload-Offset": str(at)})
        self.assertEqual(self.phone.call("POST", f"/api/v1/uploads/{uid}/complete", {})[0], 200)
        self.assertEqual(self.restore(path), (200, data))
        old.close()

    def test_03_wrong_content_is_refused(self):
        path, data = self.name(), os.urandom(CHUNK)
        up = self.phone.call("POST", "/api/v1/uploads", {"path": path, "category": "photos", "size": len(data), "mtime": 1,
                                                         "sha256": "0" * 64})[1]
        self.phone.call("PUT", f"/api/v1/uploads/{up['id']}", raw=data, headers={"X-Upload-Offset": "0"})
        self.assertEqual(self.phone.call("POST", f"/api/v1/uploads/{up['id']}/complete", {})[0], 422)
        self.assertIsNone(self.row(path))

    def test_04_versions_snapshots_and_moved_files(self):
        path = self.name("Documents", "txt")
        self.phone.upload(path, "files", b"version one")
        self.phone.upload(path, "files", b"version two")
        self.assertEqual(self.restore(path), (200, b"version two"))
        v = self.core.db.one("SELECT * FROM versions WHERE path=?", (path,))
        with self.vault.open(self.hdd1 / v["rel_path"]) as f:
            self.assertEqual(f.read(), b"version one")
        moved = self.name("Moved", "txt")
        self.assertEqual(self.phone.upload(moved, "files", b"version two")[0], "have")
        self.assertTrue(os.path.samefile(self.file(path), self.file(moved)))
        self.phone.upload("exports/sms.xml", "messages", b"<one/>")
        self.phone.upload("exports/sms.xml", "messages", b"<two/>")
        self.assertEqual(self.restore("exports/sms.xml"), (200, b"<two/>"))
        self.nothing_readable(b"version", b"Messages", b"exports/sms", b"<one/>")

    def test_05_damage_is_found_and_repaired_from_the_mirror(self):
        self.core.config.update(lambda d: d.update(mirror_location=self.loc3))
        path, data = self.name(), os.urandom(CHUNK + 99)
        self.phone.upload(path, "photos", data)
        self.wait(lambda: self.row(path)["mirrored"] == 1)
        self.assertEqual(self.file(path).read_bytes(), self.file(path, self.hdd3).read_bytes())
        for at in (HEADER + 500, 100):  # in the content, and in the details
            f = self.file(path)
            blob = bytearray(f.read_bytes())
            blob[at] ^= 1
            f.write_bytes(blob)
            self.assertEqual(self.full_check()["bad"], 0)
            self.assertEqual(self.restore(path, verify=1), (200, data))
            self.assertEqual(self.vault.meta(f)["path"], "Test_ Pixel_9_/Photos" + path.removeprefix("primary"))
        self.core.config.update(lambda d: d.update(mirror_location=None))
        self.file(path, self.hdd3).unlink()
        self.file(path).write_bytes(blob)
        self.assertEqual(self.full_check()["resend"], 1)  # no copy left: the phone sends it again
        self.assertEqual(self.phone.upload(path, "photos", data)[0]["status"], "stored")
        self.assertEqual(self.restore(path), (200, data))
        self.nothing_readable()

    def test_06_file_that_looks_encrypted(self):
        """The phone may have a file of an encrypted backup itself."""
        self.phone.upload(self.name(), "photos", b"abc")
        blob = next(f for f in files_in(self.hdd1) if f.name.endswith(SEALED) and ".incoming" not in str(f)).read_bytes()
        path = self.name(ext="protolink")
        for on in (True, False, True):
            self.switch(on)
            if on:
                self.phone.upload(path, "files", blob)
            self.assertEqual(self.restore(path), (200, blob))

    def test_08_put_back_on_the_phone(self):
        path, data = self.name(), os.urandom(CHUNK + 5)
        self.phone.upload(path, "photos", data)
        self.core.link.enabled = True
        live = LivePhone(self.phone)
        try:
            t = self.core.put_back(self.device_id, path)
            m = live.expect("file")
            self.assertEqual((m["name"], m["size"]), (path.rsplit("/", 1)[1], len(data)))
            self.assertEqual(self.phone.call("GET", f"/api/v1/link/transfers/{t['id']}")[1], data)
            mine = self.tmp / "from the PC.protolink"  # not part of the backup: sent as it is
            mine.write_bytes(b"not encrypted")
            t = self.core.link.offer_file(self.device_id, mine)
            self.assertEqual(self.phone.call("GET", f"/api/v1/link/transfers/{t['id']}")[1], b"not encrypted")
        finally:
            live.close()

    def test_07_save_copy_on_the_pc(self):
        path, data = self.name(), os.urandom(5000)
        self.phone.upload(path, "photos", data, mtime=1_600_000_000)
        out = self.tmp / "Downloads"
        out.mkdir()
        dest = self.core.save_copy(self.device_id, path, out)
        self.assertEqual((dest.name, dest.read_bytes(), int(dest.stat().st_mtime)),
                         (path.rsplit("/", 1)[1], data, 1_600_000_000))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class Videos(Server, unittest.TestCase):
    def test_small_copy(self):
        self.switch(True)
        src = self.tmp / "clip.mp4"  # without +faststart: ffmpeg has to look at the end first, as with phones' videos
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=10:duration=1", "-c:v",
                        "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)], check=True)
        path, data = self.name(ext="mp4"), src.read_bytes()
        self.assertTrue(b"ftypisom" in data and b"\0\0\0lmvhd" in data)  # what is looked for below
        self.session()
        _, sha = self.phone.upload(path, "videos", data)
        self.session(False)
        job = lambda: self.core.db.one("SELECT * FROM transcodes WHERE orig_sha256=?", (sha,))  # noqa: E731
        for _ in range(900):
            if job()["state"] not in ("queued", "running"):
                break
            time.sleep(0.1)
        self.assertEqual(job()["state"], "done", job()["error"])
        self.nothing_readable(b"ftypisom", b"\0\0\0lmvhd")
        self.wait(lambda: not (self.core.paths.data_dir / "converting").exists())
        st, small, _ = self.phone.call("GET", f"/api/v1/transcodes/{sha}/download")
        self.assertEqual((st, hashlib.sha256(small).hexdigest()), (200, job()["out_sha256"]))
        (self.tmp / "small.mp4").write_bytes(small)
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0",
                               str(self.tmp / "small.mp4")], capture_output=True, text=True).stdout.strip()
        self.assertEqual(size, "1920,1080")
        self.assertEqual(self.phone.call("POST", f"/api/v1/transcodes/{sha}/replaced", {})[0], 200)
        self.assertEqual(self.restore(path, small=1), (200, small))
        self.switch(False)
        self.assertEqual(self.restore(path, small=1), (200, small))
        self.assertEqual(self.restore(path), (200, data))
        self.switch(True)
        self.assertEqual(self.restore(path, small=1), (200, small))


class EarlierFiles(Server, unittest.TestCase):
    """What was backed up before encryption is turned on."""

    def test_10_turning_it_on_and_off_later(self):
        self.switch(False)
        self.core.config.update(lambda d: d.update(mirror_location=self.loc3))
        a, b, moved, doc = self.name(), self.name(), self.name("Moved"), self.name("Documents", "txt")
        content = {a: b"READABLE" * 100_000, b: b"", moved: b"READABLE" * 100_000}
        for p in (a, b, moved):
            self.phone.upload(p, "photos", content[p], mtime=1_500_000_000)
        for text in (b"READABLE first", b"READABLE second"):
            self.phone.upload(doc, "files", text)
            self.phone.upload("exports/calls.xml", "calls", text)
            time.sleep(1.1)  # exports have the second in their name
        content |= {doc: b"READABLE second", "exports/calls.xml": b"READABLE second"}
        self.wait(lambda: not self.core.db.query("SELECT 1 FROM files WHERE mirrored <> 1"))
        before = {p: (self.row(p)["rel_path"], self.file(p).stat().st_mtime) for p in content}
        self.assertEqual(self.file(a).read_bytes(), content[a])

        self.switch(True)
        self.nothing_readable(b"READABLE", b"Call log", b"exports/calls")
        for p, data in content.items():
            self.assertEqual(self.restore(p), (200, data), p)
            self.assertEqual(self.file(p).read_bytes(), self.file(p, self.hdd3).read_bytes())
            self.assertEqual(self.phone.upload(p, "photos", data)[0], "have")
        self.assertTrue(os.path.samefile(self.file(a), self.file(moved)))
        self.assertEqual(self.full_check()["bad"], 0)
        self.assertEqual(self.core.db.query("SELECT 1 FROM files WHERE mirrored <> 1"), [])

        self.switch(False)
        for d in self.drives:
            self.assertEqual([f for f in files_in(d) if f.name.endswith(SEALED)], [])
        for p, (rel, mtime) in before.items():
            self.assertEqual(self.row(p)["rel_path"], rel)
            self.assertEqual(self.file(p).read_bytes(), content[p])
            self.assertEqual(self.file(p, self.hdd3).read_bytes(), content[p])
            self.assertAlmostEqual(self.file(p).stat().st_mtime, mtime, delta=2)
        self.switch(True)

    def test_11_nothing_is_deleted_when_the_drive_writes_wrong_data(self):
        self.switch(False)
        path, data = self.name(), os.urandom(9000)
        self.phone.upload(path, "photos", data)
        real = seal.sha256_from_disk

        def bad(p, *a, **k):
            return "0" * 64 if str(p).endswith(seal.TMP) else real(p, *a, **k)
        with mock.patch.object(seal, "sha256_from_disk", bad):
            self.vault.turn_on(PASSWORD)
            self.wait(lambda: "store files correctly" in self.vault.status()["summary"])
            self.assertEqual(self.file(path).read_bytes(), data)
            self.assertFalse(self.row(path)["rel_path"].endswith(SEALED))
        self.core.sealer.wake.set()
        self.converted(True)
        self.assertEqual(self.restore(path), (200, data))
        self.nothing_readable()

    def test_12_interrupted_before_the_old_file_was_deleted(self):
        self.switch(False)
        path, data = self.name(), os.urandom(9000)
        self.phone.upload(path, "photos", data)
        old = self.file(path)
        with mock.patch.object(self.core.sealer, "_sweep"):
            self.vault.turn_on(PASSWORD)
            self.wait(lambda: self.row(path)["rel_path"].endswith(SEALED))
        self.assertTrue(old.exists())
        self.core.sealer.wake.set()
        self.converted(True)
        self.assertFalse(old.exists())
        self.assertEqual(self.restore(path), (200, data))

    def test_13_mirror_that_was_not_connected(self):
        self.switch(False)
        self.core.config.update(lambda d: d.update(mirror_location=self.loc3))
        path, data = self.name(), b"READABLE" * 5000
        self.phone.upload(path, "photos", data)
        self.wait(lambda: self.row(path)["mirrored"] == 1)
        marker = (self.hdd3 / MARKER).read_bytes()
        old = self.file(path, self.hdd3)
        (self.hdd3 / MARKER).unlink()
        self.vault.turn_on(PASSWORD)
        self.wait(lambda: self.row(path)["rel_path"].endswith(SEALED) and not self.core.sealer.forget_counts()
                  and self.core.sealer.counts()["sealed"] == self.core.sealer.counts()["total"])
        self.assertEqual(self.restore(path), (200, data))
        self.assertTrue(old.exists())
        (self.hdd3 / MARKER).write_bytes(marker)
        self.core.sealer.wake.set()
        self.converted(True)
        self.assertFalse(old.exists())
        self.assertEqual(self.file(path, self.hdd3).read_bytes(), self.file(path).read_bytes())
        self.nothing_readable(b"READABLE")

    def test_14_switched_back_while_working(self):
        self.switch(False)
        paths = {self.name(): os.urandom(3000) for _ in range(30)}
        for p, data in paths.items():
            self.phone.upload(p, "photos", data)
        for _ in range(4):
            self.vault.turn_on(PASSWORD)
            time.sleep(0.15)
            self.vault.turn_off()
            time.sleep(0.1)
        self.switch(True)
        for p, data in paths.items():
            self.assertEqual(self.restore(p), (200, data))
        self.nothing_readable()

    def test_17_damaged_files_that_were_kept(self):
        self.switch(False)
        path, data = self.name(), os.urandom(3000)
        self.phone.upload(path, "photos", data)
        self.file(path).write_bytes(b"READABLE damaged")
        self.phone.upload(path, "photos", data)
        self.assertEqual(len(files_in(self.devdir() / ".damaged")), 1)
        self.switch(True)
        self.wait(lambda: files_in(self.devdir() / ".damaged")[0].name.endswith(SEALED))
        self.nothing_readable(b"READABLE")
        self.assertEqual(self.restore(path), (200, data))

    def test_15_unpaired_phone(self):
        """A phone that was unpaired can come back: what is known about its backup has to stay right."""
        self.switch(False)
        other = test_e2e.PhoneClient("127.0.0.1", self.phone.port, self.phone.fp)

        def pair():
            q = dict(test_e2e.urllib.parse.parse_qsl(test_e2e.urllib.parse.urlparse(self.core.create_pairing()["uri"]).query))
            r = other.call("POST", "/api/v1/pair", {"token": q["t"], "device_name": "Other", "phone_id": "x" * 40})[1]
            other.auth = f"Bearer {r['device_id']}.{r['device_key']}"
            return r
        first = pair()
        other.upload("primary/DCIM/o.jpg", "photos", b"READABLE other phone")
        self.core.remove_device(first["device_id"])
        self.switch(True)
        self.assertEqual([f for f in files_in(self.hdd1 / "Other") if not f.name.endswith(SEALED)], [])
        again = pair()
        self.assertTrue(again["continued"])
        self.assertEqual(other.upload("primary/DCIM/o.jpg", "photos", b"READABLE other phone")[0], "have")
        st, data, _ = other.call("GET", f"/api/v1/restore/{again['device_id']}/file?path=primary/DCIM/o.jpg")
        self.assertEqual((st, data), (200, b"READABLE other phone"))
        self.core.remove_device(again["device_id"])
        shutil.rmtree(self.hdd1 / "Other")
        self.core.db.execute("DELETE FROM unpaired_files")

    def test_16_unknown_files_are_mentioned(self):
        self.switch(False)
        self.phone.upload(self.name(), "photos", b"known")
        mine = self.devdir() / "my own notes.txt"
        mine.write_text("hello")
        self.switch(True)
        self.wait(lambda: any("my own notes.txt" in e["message"] for e in self.core.events.recent(20)))
        self.assertEqual(mine.read_text(), "hello")
        mine.unlink()


class Passwords(Server, unittest.TestCase):
    """Passwords, and a PC that is gone."""

    def setUp(self):
        super().setUp()
        self.switch(True)

    def test_20_new_password_without_encrypting_again(self):
        path, data = self.name(), b"some content"
        self.phone.upload(path, "photos", data)
        before = self.file(path).read_bytes()
        self.vault.change_password("another password")
        self.assertEqual(self.file(path).read_bytes(), before)
        with self.assertRaises(WrongPassword):
            crypt.export(self.hdd1, self.tmp / "out0", PASSWORD)
        self.assertGreater(crypt.export(self.hdd1, self.tmp / "out0", "another password")["files"], 0)
        self.vault.change_password(PASSWORD)

    def test_21_everything_back_from_the_drive_alone(self):
        path, doc = self.name(), self.name("Documents", "txt")
        data = os.urandom(CHUNK * 2 + 5)
        self.phone.upload(path, "photos", data, mtime=1_600_000_000)
        self.phone.upload(doc, "files", b"old text")
        time.sleep(1.1)
        self.phone.upload(doc, "files", b"new text")
        drive, out = self.tmp / "found drive", self.tmp / "out"
        shutil.copytree(self.hdd1, drive)
        (drive / crypt.KEY_FILE).unlink()  # the readable file is enough
        before = {f: f.read_bytes() for f in files_in(drive)}
        with self.assertRaises(WrongPassword):
            crypt.export(drive, out, "not the password")
        self.assertFalse(out.exists())
        with self.assertRaises(StorageError):
            crypt.export(drive, drive / "out", PASSWORD)
        r = crypt.export(drive / "Test_ Pixel_9_", out, PASSWORD)  # choosing the phone's folder works too
        self.assertEqual((r["failed"], r["other_password"]), ([], 0))
        photo = out / "Test_ Pixel_9_/Photos" / path.removeprefix("primary/")
        self.assertEqual((photo.read_bytes(), int(photo.stat().st_mtime)), (data, 1_600_000_000))
        text = out / "Test_ Pixel_9_/Files" / doc.removeprefix("primary/")
        self.assertEqual(text.read_bytes(), b"new text")
        old = list((out / "Test_ Pixel_9_/.versions/Files/Documents").glob(f"{text.stem} (*).txt"))
        self.assertEqual([o.read_bytes() for o in old], [b"old text"])
        self.assertEqual({f: f.read_bytes() for f in files_in(drive)}, before)
        again = crypt.export(drive, out, PASSWORD)
        self.assertEqual((again["files"], again["there"]), (0, r["files"]))

        victim = next(f for f in files_in(drive) if f.stat().st_size > 2 * CHUNK)  # a damaged file doesn't stop the rest
        blob = bytearray(victim.read_bytes())
        blob[HEADER + 9] ^= 1
        victim.write_bytes(blob)
        r2 = crypt.export(drive, self.tmp / "out2", PASSWORD)
        self.assertEqual((len(r2["failed"]), r2["files"]), (1, r["files"] - 1), r2)
        self.assertEqual([f for f in files_in(self.tmp / "out2") if f.name.endswith(".part")], [])

    def test_22_key_is_gone_from_this_pc(self):
        """Nothing may be taken for damaged or be stored readable then, and the password brings everything back."""
        path, data = self.name(), os.urandom(4000)
        self.phone.upload(path, "photos", data)
        key = self.vault.file.read_bytes()
        self.vault.file.unlink()
        self.vault.reload()
        self.assertTrue(self.vault.status()["locked"])
        n = len(files_in(self.hdd1))
        self.assertEqual(self.phone.call("POST", "/api/v1/uploads", {"path": self.name(), "category": "photos", "size": 1,
                                                                     "mtime": 1, "sha256": "0" * 64})[0], 507)
        self.assertEqual(self.restore(path)[0], 507)
        self.session()
        self.session(False)
        self.core.checker.check_now()
        time.sleep(1)
        self.assertEqual(self.core.checker.status()["bad"], 0)
        self.assertEqual(len(files_in(self.hdd1)), n)
        self.core.alerts.look()
        self.assertIn("locked", [a["id"] for a in self.core.alerts.current()])
        for wrong in ("a wrong password", ""):
            for tried in (self.vault.unlock, self.vault.turn_on):
                with self.assertRaises(WrongPassword):
                    tried(wrong)
        self.vault.unlock(PASSWORD)
        self.assertEqual(json.loads(self.vault.file.read_text())["key"], json.loads(key)["key"])
        self.assertEqual(self.restore(path), (200, data))
        self.core.alerts.look()
        self.assertNotIn("locked", [a["id"] for a in self.core.alerts.current()])

    def test_23_locked_key_comes_back_when_deleted(self):
        for name in (crypt.KEY_FILE, crypt.README):
            (self.hdd1 / name).unlink()
        self.vault.put_on_drives()
        self.assertEqual(crypt.keys_on(self.hdd1), [self.vault._entry])
        (self.hdd1 / crypt.KEY_FILE).write_text("{ damaged")
        self.vault.put_on_drives()
        self.assertEqual(crypt._read_keys(self.hdd1 / crypt.KEY_FILE), [self.vault._entry])
        (self.hdd1 / (crypt.KEY_FILE + ".damaged")).unlink()

    def test_24_drive_moves_to_a_new_pc(self):
        path = self.name()
        self.phone.upload(path, "photos", b"from the first PC")
        drive = self.tmp / "moved"
        shutil.copytree(self.hdd1, drive)
        pc = HomeboundCore(self.tmp / "pc2")
        try:
            pc.storage.add_location(str(drive))
            self.assertEqual(pc.vault.status()["locked"], False)
            self.assertEqual(pc.vault.turn_on(PASSWORD), "continued")
            self.assertEqual(pc.vault._key, self.vault._key)
        finally:
            pc.db.close()
        pc = HomeboundCore(self.tmp / "pc3")  # another password: its own key, and the first one stays on the drive
        try:
            pc.storage.add_location(str(drive))
            self.assertEqual(pc.vault.turn_on("the third PC's password"), "new")
            self.assertEqual(len(crypt.keys_on(drive)), 2)
        finally:
            pc.db.close()
        self.assertGreater(crypt.export(drive, self.tmp / "out24", PASSWORD)["files"], 0)
        self.assertEqual(crypt.export(drive, self.tmp / "out24b", "the third PC's password")["files"], 0)

    def test_25_command_line(self):
        commands = cli.build_parser()._subparsers._group_actions[0].choices
        self.assertEqual(set(commands), set(cli.COMMANDS))  # __main__ starts the app for anything that isn't in there
        home = {"HOMEBOUND_HOME": str(self.tmp / "clihome"), "HOMEBOUND_BACKUP_PASSWORD": PASSWORD}
        drive = self.tmp / "clidrive"
        shutil.copytree(self.hdd1, drive)
        with mock.patch.dict(os.environ, home), mock.patch("builtins.print") as out:
            def run(*args):
                out.reset_mock()
                code = cli.main(list(args))
                return code, " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
            self.assertEqual(run("decrypt", str(drive), str(self.tmp / "cliout"))[0], 0)
            self.assertTrue(files_in(self.tmp / "cliout"))
            os.environ["HOMEBOUND_BACKUP_PASSWORD"] = "wrong password"
            self.assertEqual(run("decrypt", str(drive), str(self.tmp / "cliout2"))[0], 1)
            os.environ["HOMEBOUND_BACKUP_PASSWORD"] = PASSWORD
            self.assertEqual(run("add-location", str(drive))[0], 0)
            self.assertIn("Off", run("encryption")[1])
            self.assertEqual(run("encryption", "on")[0], 0)
            self.assertIn("On", run("encryption")[1])
            self.assertEqual(run("encryption", "password")[0], 0)
            self.assertEqual(run("encryption", "off")[0], 0)


if __name__ == "__main__":
    unittest.main()
