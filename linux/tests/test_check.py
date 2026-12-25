"""Backup check: missing and damaged files are found, repaired or sent again, and no phone gives up its original
unless the PC's copy is really good.  Runs the real server.

    python -m unittest tests/test_check.py -v      (from the linux/ folder)
"""

import os
import shutil
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_e2e  # noqa: E402
from homebound.storage import MARKER  # noqa: E402


class BackupCheck(unittest.TestCase):
    setUpClass = classmethod(test_e2e.EndToEnd.setUpClass.__func__)
    tearDownClass = classmethod(test_e2e.EndToEnd.tearDownClass.__func__)
    n = 0

    def setUp(self):
        type(self).n += 1
        self.dir = self.hdd1 / "Test_ Pixel_9_/Photos/DCIM"
        self.core.config.update(lambda d: d.update(mirror_location=None))

    def photo(self, data=None, category="photos"):
        name, data = f"{self._testMethodName}_{time.time_ns()}.jpg", data or os.urandom(50_000)
        path = f"primary/DCIM/{name}"
        r, sha = self.phone.upload(path, category, data)
        self.assertEqual(r["status"], "stored")
        return path, data, sha, self.dir / name

    def row(self, path, device=None):
        return self.core.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (device or self.device_id, path))

    def start_backup(self):
        """What the phone does: start a session, ask for lost files until the check is done."""
        st, r, _ = self.phone.call("POST", "/api/v1/session/start", {"replace_videos": True})
        self.assertEqual(st, 200, r)
        return self.lost()

    def lost(self):
        for _ in range(200):
            st, r, _ = self.phone.call("GET", "/api/v1/files/lost")
            self.assertEqual(st, 200, r)
            if not r["checking"]:
                return [i["path"] for i in r["items"]]
            time.sleep(0.05)
        self.fail("the quick check never finished")

    def finish_backup(self):
        self.phone.call("POST", "/api/v1/session/finish", {"status": "ok", "stats": {}})

    def full_check(self):
        self.finish_backup()
        self.core.checker.check_now()
        for _ in range(400):
            if not self.core.checker.status()["forced"]:
                return self.core.checker.status()
            time.sleep(0.05)
        self.fail("the full check never finished")

    def test_missing_file_is_sent_again(self):
        path, data, sha, f = self.photo()
        f.unlink()
        self.assertIn(path, self.start_backup())
        self.assertEqual(self.row(path)["problem"], "missing")
        r, _ = self.phone.upload(path, "photos", data)
        self.assertEqual(r["status"], "stored")
        self.assertEqual(f.read_bytes(), data)  # same place, same name
        self.assertNotIn(path, self.start_backup())
        self.assertEqual(self.phone.upload(path, "photos", data)[0], "have")

    def test_missing_file_is_noticed_without_waiting_for_the_check(self):
        path, data, _, f = self.photo()
        f.unlink()
        r, _ = self.phone.upload(path, "photos", data)  # e.g. after reinstalling the app
        self.assertEqual(r["status"], "stored")
        self.assertEqual(f.read_bytes(), data)

    def test_damaged_file_is_found_kept_and_sent_again(self):
        path, data, _, f = self.photo()
        bad = data[:1000] + bytes([data[1000] ^ 1]) + data[1001:]  # one flipped bit, same size
        f.write_bytes(bad)
        self.assertNotIn(path, self.start_backup())  # the quick check can't see that
        self.assertEqual(self.full_check()["resend"], 1)
        self.assertIn(path, self.lost())
        self.phone.upload(path, "photos", data)
        self.assertEqual(f.read_bytes(), data)
        aside = list((self.hdd1 / "Test_ Pixel_9_/.damaged/Photos/DCIM").glob(f"{f.stem}*"))
        self.assertEqual([a.read_bytes() for a in aside], [bad])
        self.assertEqual(self.full_check()["bad"], 0)

    def test_repaired_from_another_copy(self):
        data = os.urandom(40_000)
        path, _, _, f = self.photo(data)
        copy = path.replace("primary/DCIM/", "primary/Pictures/")
        self.assertEqual(self.phone.upload(copy, "photos", data)[0], "have")  # hard link: the same bytes on the drive
        g = self.hdd1 / "Test_ Pixel_9_/Photos/Pictures" / f.name
        self.assertTrue(os.path.samefile(f, g))
        f.unlink()
        self.assertNotIn(path, self.start_backup())
        self.assertEqual(f.read_bytes(), data)
        g.write_bytes(b"x" * len(data))  # both names damaged? No: f is a separate file now
        self.assertEqual(self.full_check()["bad"], 0)
        self.assertEqual(g.read_bytes(), data)

    def test_mirror_repairs_and_is_repaired(self):
        loc = next((l for l in self.core.storage.locations() if l["path"] == str(self.hdd3.resolve())), None) \
            or self.core.storage.add_location(str(self.hdd3), "Mirror")
        self.core.config.update(lambda d: d.update(mirror_location=loc["id"]))
        path, data, _, f = self.photo()
        m = self.hdd3 / f.relative_to(self.hdd1)
        self.wait(lambda: self.row(path)["mirrored"] == 1)
        f.write_bytes(b"y" * len(data))
        self.assertEqual(self.full_check()["bad"], 0)
        self.assertEqual(f.read_bytes(), data)
        self.wait(lambda: self.row(path)["mirrored"] == 1)
        m.write_bytes(b"z" * len(data))  # now the mirror's copy rots
        self.full_check()
        self.wait(lambda: m.read_bytes() == data)
        m.unlink()                       # or somebody deletes it / the mirror drive is replaced by an empty one
        self.start_backup()
        self.wait(lambda: m.exists() and m.read_bytes() == data)

    def test_unplugged_drive_is_not_a_lost_backup(self):
        path, data, _, f = self.photo()
        marker = (self.hdd1 / MARKER).read_bytes()
        shutil.move(self.hdd1, self.tmp / "unplugged")
        self.hdd1.mkdir()  # an empty mount point
        try:
            self.assertEqual(self.start_backup(), [])
            self.assertEqual(self.full_check()["bad"], 0)
            self.assertEqual(self.phone.upload(path, "photos", data)[0], "have")
        finally:
            self.hdd1.rmdir()
            shutil.move(self.tmp / "unplugged", self.hdd1)
        self.assertEqual((self.hdd1 / MARKER).read_bytes(), marker)
        self.assertEqual(self.full_check()["bad"], 0)

    def test_file_put_back_by_hand(self):
        path, data, _, f = self.photo()
        f.rename(f.with_suffix(".away"))
        self.assertIn(path, self.start_backup())
        f.with_suffix(".away").rename(f)
        self.assertNotIn(path, self.start_backup())
        self.assertIsNone(self.row(path)["problem"])

    def test_gone_from_the_phone_too(self):
        path, _, _, f = self.photo()
        self.phone.call("POST", "/api/v1/files/deleted", {"paths": [path]})
        f.unlink()
        self.assertNotIn(path, self.start_backup())  # no use asking the phone
        self.assertEqual(self.full_check()["lost"], 1)
        self.assertIn("no longer on the phone", " ".join(e["message"] for e in self.core.events.recent(20)))
        self.core.db.execute("DELETE FROM files WHERE path=?", (path,))

    def test_changed_file_after_damage_keeps_versions_honest(self):
        path, data, _, f = self.photo()
        f.write_bytes(b"short")
        self.start_backup()
        new = os.urandom(3000)
        self.phone.upload(path, "photos", new)
        self.assertEqual(f.read_bytes(), new)
        self.assertIsNone(self.core.db.one("SELECT 1 FROM versions WHERE path=?", (path,)))  # not filed as a good old version

    def test_lost_list_has_pages(self):
        paths = []
        for _ in range(5):
            path, _, _, f = self.photo()
            f.unlink()
            paths.append(path)
        self.start_backup()
        dev = {"id": self.device_id}
        got, after = [], ""
        while after is not None:
            page = self.core.lost_files(dev, after, limit=2)
            got += [i["path"] for i in page["items"]]
            after = page["next"]
        self.assertEqual(got, sorted(paths))
        self.core.db.execute(f"DELETE FROM files WHERE path IN ({','.join('?' * 5)})", paths)

    # ----------------------------------------------------------------- restore
    def mirrored(self):
        loc = next((l for l in self.core.storage.locations() if l["path"] == str(self.hdd3.resolve())), None) \
            or self.core.storage.add_location(str(self.hdd3), "Mirror")
        self.core.config.update(lambda d: d.update(mirror_location=loc["id"]))
        path, data, sha, f = self.photo()
        self.wait(lambda: self.row(path)["mirrored"] == 1)
        return path, data, f, self.hdd3 / f.relative_to(self.hdd1)

    def restore(self, path, verify=False, start=0):
        q = test_e2e.urllib.parse.urlencode({"path": path, **({"verify": 1} if verify else {})})
        st, r, _ = self.phone.call("GET", f"/api/v1/restore/{self.device_id}/file?{q}", headers={"Range": f"bytes={start}-"})
        return st, r

    def test_restore_from_the_mirror_when_the_drive_died(self):
        path, data, f, m = self.mirrored()
        only, _, _, _ = self.photo()
        self.wait(lambda: self.row(only)["mirrored"] == 1)
        (self.hdd3 / self.row(only)["rel_path"]).unlink()
        marker = self.hdd1 / MARKER
        marker.rename(self.hdd1 / "away")
        try:
            self.assertEqual(self.restore(path), (200, data))
            self.assertEqual(self.restore(path, start=20_000), (206, data[20_000:]))  # a download that the dead drive began
            self.assertEqual(self.restore(path, verify=True), (200, data))
            self.assertEqual(self.restore(only)[0], 507)  # really nowhere: says that the drive is offline
            # the dead drive is taken out of the list and the mirror becomes a normal drive
            locs = self.core.config.get("locations")
            self.core.storage.remove_location(self.loc1)
            self.core.config.update(lambda d: d.update(mirror_location=None))
            try:
                self.assertEqual(self.restore(path), (200, data))
            finally:
                self.core.config.update(lambda d: d.update(locations=locs))
            m.write_bytes(b"q" * len(data))  # the last copy is damaged as well
            self.assertEqual(self.restore(path, verify=True)[0], 507)
        finally:
            (self.hdd1 / "away").rename(marker)
        self.assertEqual(self.restore(path), (200, data))
        self.assertEqual(sum("Restoring from the mirror" in e["message"] for e in self.core.events.recent(300)), 1)

    def test_restore_when_the_main_copy_is_bad(self):
        path, data, f, m = self.mirrored()
        f.unlink()
        self.assertEqual(self.restore(path), (200, data))
        path, data, f, m = self.mirrored()
        f.write_bytes(b"w" * len(data))                                  # same size: only the phone notices...
        self.assertEqual(self.restore(path), (200, b"w" * len(data)))
        self.assertEqual(self.restore(path, verify=True), (200, data))  # ...asks again, and the PC repairs its copy
        self.assertEqual(f.read_bytes(), data)

    def test_restore_bad_file_without_another_copy(self):
        path, data, _, f = self.photo()
        f.write_bytes(b"w" * len(data))
        st, r = self.restore(path, verify=True)
        self.assertEqual((st, r["error"]), (404, "file_damaged"))
        f.unlink()
        self.assertEqual(self.restore(path)[0], 404)
        self.phone.upload(path, "photos", data)
        self.assertEqual(self.restore(path), (200, data))

    def test_restore_continues_after_a_read_error(self):
        """A bad sector: the drive fails in the middle of the file.  The next try must not stop there again."""
        path, data, f, m = self.mirrored()
        from homebound import crypt
        real, target = open, str(f.resolve())

        class BadSector:
            def __init__(self, file): self.file, self.n = file, 0
            def __enter__(self): return self
            def __exit__(self, *a): self.file.close()
            def __getattr__(self, name): return getattr(self.file, name)
            def read(self, n=-1):
                self.n += 1
                if self.n > 1:
                    raise OSError(5, "Input/output error")
                return self.file.read(10_000)

        def bad_open(p, *a, **k):
            file = real(p, *a, **k)
            return BadSector(file) if str(Path(p).resolve()) == target and f.exists() and f.read_bytes() == data and bad[0] else file
        bad = [True]
        crypt.open = bad_open  # Vault.open, for restoring and checking
        try:
            try:
                got = self.restore(path)[1]
            except test_e2e.http.client.IncompleteRead as e:
                got = e.partial
            self.assertEqual(got, data[:10_000])
            self.wait(lambda: any((self.hdd1 / "Test_ Pixel_9_/.damaged/Photos/DCIM").glob(f"{f.stem}*")))
            bad[0] = False  # the repaired copy is on other sectors
            self.assertEqual(self.restore(path, start=10_000), (206, data[10_000:]))
        finally:
            del crypt.open

    # ------------------------------------------------------------------ videos
    def ready_copy(self):
        """A video whose small copy is ready for the phone (without needing ffmpeg)."""
        data = os.urandom(90_000)
        path, _, sha, f = self.photo(data)
        small, rel = b"small" * 100, f"Test_ Pixel_9_/.transcoded/{sha}.mp4"
        out = self.hdd1 / rel
        out.parent.mkdir(exist_ok=True)
        out.write_bytes(small)
        now = time.time()
        self.core.db.execute(
            "INSERT INTO transcodes(device_id, orig_sha256, path, state, location_id, out_rel, out_sha256, out_size, "
            "orig_size, created, updated) VALUES (?,?,?,'done',?,?,?,?,?,?,?)",
            (self.device_id, sha, path, self.loc1, rel, test_e2e.hashlib.sha256(small).hexdigest(), len(small), len(data), now, now))
        return path, data, sha, f, small

    def offered(self, sha):
        return sha in [i["orig_sha256"] for i in self.phone.call("GET", "/api/v1/transcodes")[1]["items"]]

    def fetch(self, sha):
        return self.phone.call("GET", f"/api/v1/transcodes/{sha}/download")

    def test_original_missing_no_swap(self):
        path, data, sha, f, small = self.ready_copy()
        self.assertTrue(self.offered(sha))
        f.unlink()
        self.assertFalse(self.offered(sha))
        st, r, _ = self.fetch(sha)
        self.assertEqual((st, r["error"]), (409, "original_not_safe"))
        self.assertIn(path, self.start_backup())
        self.phone.upload(path, "photos", data)
        self.assertTrue(self.offered(sha))  # safe again
        self.assertEqual(self.fetch(sha)[1], small)

    def test_original_damaged_no_swap(self):
        path, data, sha, f, small = self.ready_copy()
        f.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        self.assertTrue(self.offered(sha))        # looks fine from outside...
        self.assertEqual(self.fetch(sha)[0], 409)  # ...but it is read completely before the phone gets the small copy
        self.assertFalse(self.offered(sha))
        self.phone.upload(path, "photos", data)
        self.assertEqual(self.fetch(sha)[1], small)

    def test_phone_does_not_wait_for_a_bad_original(self):
        path, data, sha, f, _ = self.ready_copy()
        f.unlink()
        self.start_backup()
        self.core.db.execute("UPDATE transcodes SET state='queued' WHERE orig_sha256=?", (sha,))
        self.assertEqual(self.phone.call("GET", "/api/v1/transcodes")[1]["pending"], 0)
        self.core.db.execute("DELETE FROM transcodes WHERE orig_sha256=?", (sha,))
        self.phone.upload(path, "photos", data)

    def test_original_damaged_right_after_a_check(self):
        path, data, sha, f, small = self.ready_copy()
        self.assertEqual(self.full_check()["bad"], 0)
        f.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        self.assertEqual(self.fetch(sha)[0], 409)  # a check from a second ago isn't good enough
        self.phone.upload(path, "photos", data)
        self.assertEqual(self.fetch(sha)[1], small)
        f.unlink()                                 # gone during an interrupted download
        self.assertEqual(self.fetch(sha)[0], 409)
        self.phone.upload(path, "photos", data)

    def test_original_lost_after_the_swap(self):
        path, data, sha, f, small = self.ready_copy()
        self.phone.call("POST", f"/api/v1/transcodes/{sha}/replaced", {})
        f.unlink()
        self.assertIn(path, self.start_backup())
        self.assertEqual(self.full_check()["lost"], 1)
        self.assertEqual(self.phone.upload(path, "photos", small)[0], "have")  # the PC still has the small copy
        (self.hdd1 / f"Test_ Pixel_9_/.transcoded/{sha}.mp4").unlink()
        self.assertEqual(self.phone.upload(path, "photos", small)[0]["status"], "stored")  # better than nothing
        self.assertEqual(f.read_bytes(), small)
        self.assertEqual(self.full_check()["bad"], 0)

    def test_old_database_is_upgraded(self):
        import sqlite3
        from homebound import db as dbmod
        p = self.tmp / "old.sqlite3"
        c = sqlite3.connect(p)
        c.executescript(dbmod.SCHEMA)
        c.execute("INSERT INTO files VALUES ('d','p','photos',1,1,'s','l','r',1,1,0,0)")
        c.commit()
        c.close()
        d = dbmod.Database(p)
        self.assertEqual(tuple(d.one("SELECT problem, checked_at, verified_at FROM files")), (None, 0, 0))
        d.close()

    def wait(self, ok, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            try:
                if ok():
                    return
            except OSError:
                pass
            time.sleep(0.05)
        self.fail("timeout")


if __name__ == "__main__":
    unittest.main()
