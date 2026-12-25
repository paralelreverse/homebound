"""Tests of looking through a backup and getting single files back, on the phone and on the PC.

    python -m unittest tests/test_browse.py -v      (from the linux/ folder)
"""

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
from test_link import LivePhone  # noqa: E402

from homebound.core import ApiError, HomeboundCore  # noqa: E402
from homebound.link import LinkError  # noqa: E402

CAMERA = "primary/DCIM/Camera"
FILES = {  # path: (category, content, date)
    f"{CAMERA}/IMG_1.jpg": ("photos", b"one", 1000),
    f"{CAMERA}/IMG_2.jpg": ("photos", b"two two", 3000),
    f"{CAMERA}/IMG_3.jpg": ("photos", b"three", 2000),
    f"{CAMERA}/VID_1.mp4": ("videos", b"video", 4000),
    "primary/DCIM/Trip & more/Bär 100% sure.jpg": ("photos", b"bear", 5000),
    "primary/DCIM-2/other.jpg": ("photos", b"other", 6000),
    "primary/DCIM0.txt": ("files", b"next to it", 7000),
    "primary/Documents/100x sure.txt": ("files", b"text", 8000),
    "sd-1234-ABCD/Music/song.mp3": ("music", b"song", 9000),
    "exports/sms.xml": ("messages", b"<smses/>", 9500),
}
ALL = "photos,videos,music,files"


class Browse(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="homebound-browse-"))
        cls.hdd = cls.tmp / "hdd"
        cls.hdd.mkdir()
        cls.core = HomeboundCore(cls.tmp / "home")
        cls.core.config.update(lambda d: (d.update(port=free_port(), discovery_port=free_port(socket.SOCK_DGRAM), min_free_gb=0),
                                          d["transcode"].update(enabled=False)))
        cls.core.storage.add_location(str(cls.hdd), "HDD")
        cls.core.link.enabled = True
        cls.core.link.download_dir = cls.tmp / "Downloads"
        cls.core.start()
        cls.phone, cls.id = cls.pair("Pixel")
        cls.other, _ = cls.pair("Galaxy")
        for path, (category, data, date) in FILES.items():
            cls.phone.upload(path, category, data, mtime=date)
        cls.phone.call("POST", "/api/v1/files/deleted", {"paths": [f"{CAMERA}/IMG_2.jpg", "primary/DCIM-2/other.jpg"]})

    @classmethod
    def pair(cls, name):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(cls.core.create_pairing()["uri"]).query))
        c = PhoneClient("127.0.0.1", int(q["p"]), q["fp"])
        st, creds, _ = c.call("POST", "/api/v1/pair", {"token": q["t"], "device_name": name})
        assert st == 200, creds
        c.auth = f"Bearer {creds['device_id']}.{creds['device_key']}"
        return c, creds["device_id"]

    @classmethod
    def tearDownClass(cls):
        cls.core.stop()
        cls.core.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def browse(self, client=None, **q):
        return (client or self.phone).call("GET", f"/api/v1/restore/{self.id}/browse?" + urllib.parse.urlencode(q))[:2]

    def look(self, **q):
        st, r = self.browse(**q)
        self.assertEqual(st, 200, r)
        return [(f["name"], f["files"]) for f in r["folders"]], [f["path"].rsplit("/", 1)[-1] for f in r["files"]], r

    def test_folders(self):
        folders, files, _ = self.look(categories=ALL)
        self.assertEqual((folders, files), ([("primary", 8), ("sd-1234-ABCD", 1)], []))
        self.assertIn(("exports", 1), self.look()[0])  # the PC shows the lists of messages, calls, ... too

        folders, files, r = self.look(path="primary", categories=ALL)
        self.assertEqual(folders, [("DCIM", 5), ("DCIM-2", 1), ("Documents", 1)])
        self.assertEqual(files, ["DCIM0.txt"])
        self.assertEqual(r["folders"][0]["path"], "primary/DCIM")
        self.assertEqual(r["folders"][0]["bytes"], 3 + 7 + 5 + 5 + 4)

        # neighbours with a similar name don't get in; a slash at the end doesn't matter
        for path in ("primary/DCIM", "primary/DCIM/"):
            self.assertEqual(self.look(path=path)[:2], ([("Camera", 4), ("Trip & more", 1)], []))
        self.assertEqual(self.look(path="primary/DCIM/Trip & more")[1], ["Bär 100% sure.jpg"])
        self.assertEqual(self.look(path="primary/nothing")[:2], ([], []))

    def test_newest_first_in_pages(self):
        folders, files, r = self.look(path=CAMERA)
        self.assertEqual((folders, files), ([], ["VID_1.mp4", "IMG_2.jpg", "IMG_3.jpg", "IMG_1.jpg"]))
        self.assertEqual([f["deleted"] for f in r["files"]], [False, True, False, False])
        self.assertFalse(r["more"])
        self.assertEqual(self.look(path=CAMERA, limit=3)[2]["more"], True)
        _, files, r = self.look(path=CAMERA, limit=3, offset=3)
        self.assertEqual((files, r["more"]), (["IMG_1.jpg"], False))
        self.assertEqual(self.browse(offset="x")[0], 400)

    def test_search(self):
        self.assertEqual(self.look(search="img")[1], ["IMG_2.jpg", "IMG_3.jpg", "IMG_1.jpg"])
        self.assertEqual(self.look(search="dcim 3.jpg")[1], ["IMG_3.jpg"])  # every word, also in the folder's name
        self.assertEqual(self.look(search="sure", path="primary/Documents")[1], ["100x sure.txt"])
        self.assertEqual(self.look(search="100% sure")[1], ["Bär 100% sure.jpg"])  # % and _ are nothing special
        self.assertEqual(self.look(search="img!1")[1], [])
        self.assertEqual(self.look(search="' OR 1=1 --")[1], [])
        self.assertEqual(self.look(search="img")[0], [])

    def test_only_deleted(self):
        self.assertEqual(self.look(path="primary", deleted=1)[0], [("DCIM", 1), ("DCIM-2", 1)])
        self.assertEqual(self.look(path=CAMERA, deleted=1)[1], ["IMG_2.jpg"])
        self.assertEqual(self.look(search="jpg", deleted=1)[1], ["other.jpg", "IMG_2.jpg"])

    def test_not_other_phones(self):
        self.assertEqual(self.browse(client=self.other)[0], 403)
        _, other_id = self.pair("Third")
        self.core.set_restore_access(other_id, True)
        self.assertEqual(self.browse(client=self.other)[0], 403)

    def test_part_of_a_file(self):
        """Enough for the small picture that is stored at the start of a photo."""
        url = f"/api/v1/restore/{self.id}/file?path=" + urllib.parse.quote(f"{CAMERA}/IMG_2.jpg")
        for wanted, (status, body) in {"bytes=0-2": (206, b"two"), "bytes=4-5": (206, b"tw"), "bytes=4-": (206, b"two"),
                                       "bytes=0-99": (200, b"two two"), "bytes=3-1": (206, b""), "bytes=0-": (200, b"two two"),
                                       "bytes=99-": (416, None)}.items():
            st, got, r = self.phone.call("GET", url, headers={"Range": wanted})
            self.assertEqual(st, status, wanted)
            if body is not None:
                self.assertEqual(got, body, wanted)
                self.assertEqual(int(r.getheader("Content-Length")), len(body))

    def test_save_on_the_pc(self):
        dest = self.core.save_copy(self.id, f"{CAMERA}/IMG_2.jpg")
        self.assertEqual((dest.name, dest.read_bytes(), int(dest.stat().st_mtime)), ("IMG_2.jpg", b"two two", 3000))
        dest.write_bytes(b"edited")  # it is a copy: the backup stays as it is
        again = self.core.save_copy(self.id, f"{CAMERA}/IMG_2.jpg")
        self.assertEqual((again.name, again.read_bytes()), ("IMG_2 (2).jpg", b"two two"))
        self.assertEqual(list(dest.parent.glob("*.part")), [])
        with self.assertRaises(ApiError):
            self.core.save_copy(self.id, "primary/unknown.jpg")
        with self.assertRaises(ApiError):
            self.core.save_copy("0" * 16, f"{CAMERA}/IMG_2.jpg")

    def test_a_damaged_file_is_not_saved(self):
        phone, device = self.pair("Fourth")
        phone.upload("primary/Pictures/bad.jpg", "photos", b"good content")
        next(self.hdd.rglob("bad.jpg")).write_bytes(b"evil content")
        with self.assertRaises(ApiError) as e:
            self.core.save_copy(device, "primary/Pictures/bad.jpg")
        self.assertEqual(e.exception.code, "file_damaged")
        self.assertFalse((self.tmp / "Downloads" / "bad.jpg").exists())

    def test_put_back_on_the_phone(self):
        with self.assertRaises(LinkError):  # not connected
            self.core.put_back(self.id, f"{CAMERA}/IMG_2.jpg")
        live = LivePhone(self.phone)
        try:
            t = self.core.put_back(self.id, f"{CAMERA}/IMG_2.jpg")
            m = live.expect("file")
            self.assertEqual((m["name"], m["folder"], m["size"], m["mtime"]), ("IMG_2.jpg", CAMERA, 7, 3000))
            self.assertEqual(m["sha256"], self.core.db.one("SELECT sha256 FROM files WHERE path=?", (f"{CAMERA}/IMG_2.jpg",))[0])
            self.assertEqual(self.phone.call("GET", f"/api/v1/link/transfers/{t['id']}")[1], b"two two")
        finally:
            live.close()


if __name__ == "__main__":
    unittest.main()
