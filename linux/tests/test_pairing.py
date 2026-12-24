"""Pairing the same phone again: its backup continues instead of starting a second one.  Runs the real server.

    python -m unittest tests/test_pairing.py -v      (from the linux/ folder)
"""

import hashlib
import os
import shutil
import socket
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_e2e import PhoneClient, free_port  # noqa: E402

from homebound.core import HomeboundCore  # noqa: E402
from homebound.db import Database  # noqa: E402


class PairAgain(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="homebound-pair-"))
        self.drives = [self.tmp / "hdd1", self.tmp / "hdd2"]
        for d in self.drives:
            d.mkdir()
        self.core = HomeboundCore(self.tmp / "home")
        self.core.config.update(lambda d: (d.update(port=free_port(), discovery_port=free_port(socket.SOCK_DGRAM),
                                                    min_free_gb=0), d["transcode"].update(enabled=False)))
        self.loc = self.core.storage.add_location(str(self.drives[0]), "HDD 1")["id"]
        self.core.start()
        self.messages = []
        self.core.events.listeners.append(lambda *a: self.messages.append(" ".join(str(x) for x in a)))

    def tearDown(self):
        self.core.stop()
        self.core.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pair(self, phone="A", name="Pixel", restore=False):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.core.create_pairing(restore=restore)["uri"]).query))
        c = PhoneClient("127.0.0.1", int(q["p"]), q["fp"])
        body = {"token": q["t"], "device_name": name}
        if phone:
            body["phone_id"] = self.phone_id(phone)
        st, r, _ = c.call("POST", "/api/v1/pair", body)
        self.assertEqual(st, 200, r)
        c.auth, c.id, c.continued = f"Bearer {r['device_id']}.{r['device_key']}", r["device_id"], r["continued"]
        return c

    @staticmethod
    def phone_id(phone):
        return hashlib.sha256(phone.encode()).hexdigest()

    def ok(self, client, method, path, body=None):
        st, r, _ = client.call(method, path, body)
        self.assertEqual(st, 200, r)
        return r

    def on_disk(self):
        return sorted(p.relative_to(self.drives[0]).as_posix() for p in self.drives[0].rglob("*.jpg"))

    def test_reinstalled_app(self):
        a = self.pair()
        self.assertFalse(a.continued)
        photo = os.urandom(50_000)
        a.upload("primary/DCIM/a.jpg", "photos", photo)
        self.core.set_restore_access(a.id, True)
        again = self.pair(name="My Pixel")
        self.assertTrue(again.continued)
        self.assertEqual(again.id, a.id)
        self.assertEqual(a.call("GET", "/api/v1/status")[0], 401)      # the old key is worthless
        self.assertEqual(again.upload("primary/DCIM/a.jpg", "photos", photo)[0], "have")
        again.upload("primary/DCIM/b.jpg", "photos", os.urandom(50_000))
        self.assertEqual(self.on_disk(), ["Pixel/Photos/DCIM/a.jpg", "Pixel/Photos/DCIM/b.jpg"])
        devices = self.core.list_devices()
        self.assertEqual([(d["name"], d["files"], d["restore_access"]) for d in devices], [("My Pixel", 2, 1)])
        self.assertNotIn("phone_key", devices[0])
        self.assertTrue(any("again" in m and "continues" in m for m in self.messages), self.messages)

    def test_unpaired_on_the_pc(self):
        a = self.pair()
        photo, note = os.urandom(50_000), os.urandom(2_000)
        a.upload("primary/DCIM/a.jpg", "photos", photo)
        a.upload("primary/note.txt", "files", b"first version")
        a.upload("primary/note.txt", "files", note)
        self.core.set_restore_access(a.id, True)
        before = [dict(r) for r in self.core.db.query("SELECT * FROM files ORDER BY path")]
        self.core.remove_device(a.id)
        self.assertEqual(a.call("GET", "/api/v1/status")[0], 401)
        self.assertEqual(self.core.list_devices(), [])
        self.assertEqual(self.core.db.one("SELECT COUNT(*) FROM files")[0], 0)
        other = self.pair("B")                                          # another phone with the same name
        self.assertFalse(other.continued)
        other.upload("primary/DCIM/other.jpg", "photos", os.urandom(1_000))
        self.assertEqual(self.ok(other, "GET", "/api/v1/files/known")["items"],
                         [{"path": "primary/DCIM/other.jpg", "category": "photos"}])
        again = self.pair()
        self.assertTrue(again.continued)
        self.assertEqual([dict(r) for r in self.core.db.query("SELECT * FROM files WHERE device_id=? ORDER BY path", (a.id,))],
                         before)
        self.assertEqual(self.core.db.one("SELECT COUNT(*) FROM versions WHERE device_id=?", (a.id,))[0], 1)
        self.assertEqual(self.core.db.one("SELECT COUNT(*) FROM unpaired_files")[0], 0)
        self.assertEqual(again.upload("primary/DCIM/a.jpg", "photos", photo)[0], "have")
        self.assertEqual(self.on_disk(), ["Pixel (2)/Photos/DCIM/other.jpg", "Pixel/Photos/DCIM/a.jpg"])
        access = {d["id"]: d["restore_access"] for d in self.core.list_devices()}
        self.assertEqual(access[a.id], 0)                               # unpairing took the permission away

    def test_app_that_does_not_say_who_it_is(self):
        """Apps before 1.3: a new phone every time, as before; recognised once an updated app has made a backup."""
        a = self.pair(None)
        a.upload("primary/DCIM/a.jpg", "photos", b"a" * 1000)
        b = self.pair(None)
        self.assertFalse(b.continued)
        self.assertNotEqual(a.id, b.id)
        self.ok(a, "POST", "/api/v1/session/start", {"phone_id": self.phone_id("A")})
        self.ok(b, "POST", "/api/v1/session/start", {"phone_id": self.phone_id("A")})  # taken: can't get at a's backup
        self.assertEqual(self.pair().id, a.id)
        short = self.pair(None)
        self.ok(short, "POST", "/api/v1/session/start", {"phone_id": "x"})
        self.assertFalse({d["id"]: d["recognisable"] for d in self.core.list_devices()}[short.id])
        self.core.remove_device(b.id)                                   # can't be recognised: forgotten
        self.assertEqual(self.core.db.one("SELECT COUNT(*) FROM unpaired_devices")[0], 0)

    def test_other_phones_stay_apart(self):
        a = self.pair("A")
        a.upload("primary/DCIM/a.jpg", "photos", b"a" * 1000)
        b = self.pair("B")
        self.assertFalse(b.continued)
        self.assertNotEqual(a.id, b.id)
        self.assertEqual(self.ok(b, "GET", "/api/v1/files/known")["items"], [])
        self.assertEqual(b.call("GET", f"/api/v1/restore/{a.id}/manifest")[0], 403)

    def test_files_deleted_meanwhile(self):
        a = self.pair()
        for n in range(5):
            a.upload(f"primary/DCIM/{n}.jpg", "photos", os.urandom(1_000))
        self.core.remove_device(a.id)
        again = self.pair()
        page = self.core.known_files({"id": a.id}, limit=2)
        self.assertEqual([i["path"][-5] for i in page["items"]], ["0", "1"])
        self.assertEqual([i["path"][-5] for i in self.core.known_files({"id": a.id}, page["next"], 9)["items"]], ["2", "3", "4"])
        self.ok(again, "POST", "/api/v1/files/deleted", {"paths": ["primary/DCIM/3.jpg"]})
        self.assertEqual(len(self.ok(again, "GET", "/api/v1/files/known")["items"]), 4)
        self.assertEqual(len(self.on_disk()), 5)                        # the PC keeps it

    def test_files_that_are_gone_are_sent_again(self):
        """While the phone was unpaired, one file was deleted by hand; then its drive was replaced."""
        a = self.pair()
        photos = {f"primary/DCIM/{n}.jpg": os.urandom(1_000) for n in range(3)}
        for path, data in photos.items():
            a.upload(path, "photos", data)
        self.core.remove_device(a.id)
        (self.drives[0] / "Pixel/Photos/DCIM/0.jpg").unlink()
        again = self.pair()
        got = [again.upload(p, "photos", d)[0] for p, d in photos.items()]
        self.assertEqual([g if g == "have" else g["duplicate"] for g in got], [False, "have", "have"])

        self.core.remove_device(a.id)
        self.core.storage.add_location(str(self.drives[1]), "HDD 2")
        self.core.storage.remove_location(self.loc)
        again = self.pair()
        for path, data in photos.items():
            r, _ = again.upload(path, "photos", data)
            self.assertNotEqual(r, "have", path)
            self.assertFalse(r["duplicate"], path)
            self.assertEqual((self.drives[1] / "Pixel/Photos" / path.partition("/")[2]).read_bytes(), data)
        self.assertEqual(len(self.on_disk()), 3)                        # nothing on the old drive was touched

    def test_small_copy_on_the_phone(self):
        """The phone swapped a 4K video for its small copy.  Later it must not count as a new, changed video."""
        a, path = self.pair(), "primary/DCIM/v.mp4"
        big, small = os.urandom(90_000), os.urandom(10_000)
        _, sha = a.upload(path, "videos", big)
        self.core.db.execute("INSERT INTO transcodes(device_id, orig_sha256, path, state, out_sha256, out_size, orig_size, "
                             "created, updated) VALUES (?,?,?,'delivered',?,?,?,1,1)",
                             (a.id, sha, path, hashlib.sha256(small).hexdigest(), len(small), len(big)))
        for unpair in (False, True):
            if unpair:
                self.core.remove_device(a.id)
            self.assertEqual(self.pair().upload(path, "videos", small)[0], "have")
            self.assertEqual(self.core.db.one("SELECT sha256 FROM files WHERE path=?", (path,))[0], sha)
        self.assertEqual((self.drives[0] / "Pixel/Videos/DCIM/v.mp4").read_bytes(), big)

    def test_removed_drive_with_a_mirror(self):
        """The mirror drive still has the files: they needn't be sent again."""
        a = self.pair()
        a.upload("primary/DCIM/a.jpg", "photos", b"a" * 1000)
        shutil.copytree(self.drives[0] / "Pixel", self.drives[1] / "Pixel")
        self.core.storage.add_location(str(self.drives[1]), "HDD 2")
        self.core.storage.remove_location(self.loc)
        self.assertEqual(self.pair().upload("primary/DCIM/a.jpg", "photos", b"a" * 1000)[0], "have")

    def test_database_of_an_older_version(self):
        """Columns added later must also reach the tables of unpaired phones."""
        path = self.tmp / "old.db"
        Database(path).close()
        db = Database(path)
        for table in db.PER_PHONE:
            self.assertEqual(sorted(db._columns(table)), sorted(db._columns(f"unpaired_{table}")))
        db.conn.execute("ALTER TABLE files ADD COLUMN later TEXT")
        db._migrate()
        self.assertIn("later", db._columns("unpaired_files"))
        db.close()


if __name__ == "__main__":
    unittest.main()
