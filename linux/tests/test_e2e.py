"""End-to-end test: runs the real server and talks to it like the phone does.

    python -m unittest tests/test_e2e.py -v      (from the linux/ folder)

Needs ffmpeg + ffprobe on PATH for the video test (skipped otherwise).
"""

import contextlib
import hashlib
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homebound.core import HomeboundCore  # noqa: E402
from homebound.storage import MARKER  # noqa: E402


def free_port(kind=socket.SOCK_STREAM) -> int:
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class PhoneClient:
    """Minimal re-implementation of the Android client's protocol."""

    def __init__(self, host, port, fingerprint):
        self.host, self.port, self.fp = host, port, fingerprint
        self.auth = None
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE  # we pin the fingerprint instead (like the app)

    def conn(self):
        c = http.client.HTTPSConnection(self.host, self.port, context=self.ctx, timeout=60)
        c.connect()
        got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest()
        assert got == self.fp, "certificate pin mismatch"
        return c

    def call(self, method, path, body=None, headers=None, raw=None):
        c = self.conn()
        h = dict(headers or {})
        if self.auth:
            h["Authorization"] = self.auth
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        if body is not None:
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        payload = r.read()
        c.close()
        try:
            return r.status, json.loads(payload), r
        except ValueError:
            return r.status, payload, r

    def upload(self, path, category, data: bytes, mtime=1_700_000_000, split=None):
        sha = hashlib.sha256(data).hexdigest()
        st, res, _ = self.call("POST", "/api/v1/files/check", {"files": [{"path": path, "sha256": sha,
                                                                         "size": len(data), "category": category}]})
        assert st == 200, res
        if res["results"][0]["status"] == "have":
            return "have", sha
        st, up, _ = self.call("POST", "/api/v1/uploads", {"path": path, "category": category, "size": len(data),
                                                         "mtime": mtime, "sha256": sha})
        assert st == 200, up
        offset = up["offset"]
        if split:  # simulate a dropped connection half way
            st, r, _ = self.call("PUT", f"/api/v1/uploads/{up['id']}", raw=data[:split],
                                 headers={"X-Upload-Offset": "0"})
            assert st == 200 and r["offset"] == split, r
            st, r, _ = self.call("GET", f"/api/v1/uploads/{up['id']}")
            offset = r["offset"]
            # wrong offset must be refused
            st, r, _ = self.call("PUT", f"/api/v1/uploads/{up['id']}", raw=b"xx", headers={"X-Upload-Offset": "0"})
            assert st == 409 and r["offset"] == split, (st, r)
        st, r, _ = self.call("PUT", f"/api/v1/uploads/{up['id']}", raw=data[offset:],
                             headers={"X-Upload-Offset": str(offset)})
        assert st == 200 and r["offset"] == len(data), r
        st, r, _ = self.call("POST", f"/api/v1/uploads/{up['id']}/complete", {})
        assert st == 200, r
        return r, sha


def lost_connection(phone, path, category, data: bytes, sent: int):
    """Starts an upload and goes silent after `sent` bytes, as when Wi-Fi drops: the PC isn't told.
    Returns the announcement, the upload's id and the connection, which has to stay referenced."""
    announce = {"path": path, "category": category, "size": len(data), "mtime": 1, "sha256": hashlib.sha256(data).hexdigest()}
    uid = phone.call("POST", "/api/v1/uploads", announce)[1]["id"]
    c = phone.conn()
    c.putrequest("PUT", f"/api/v1/uploads/{uid}")
    for k, v in (("Authorization", phone.auth), ("X-Upload-Offset", "0"), ("Content-Length", str(len(data)))):
        c.putheader(k, v)
    c.endheaders()
    c.send(data[:sent])
    time.sleep(0.5)  # it has arrived
    return announce, uid, c


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="homebound-test-"))
        cls.hdd1, cls.hdd2, cls.hdd3 = (cls.tmp / n for n in ("hdd1", "hdd2", "hdd3"))
        for d in (cls.hdd1, cls.hdd2, cls.hdd3):
            d.mkdir()
        cls.core = HomeboundCore(cls.tmp / "home")
        port, dport = free_port(), free_port(socket.SOCK_DGRAM)
        cls.core.config.update(lambda d: d.update(port=port, discovery_port=dport, min_free_gb=0))
        cls.core.config.update(lambda d: d["transcode"].update(encoder="cpu", quality="small"))
        l1 = cls.core.storage.add_location(str(cls.hdd1), "HDD 1")
        l2 = cls.core.storage.add_location(str(cls.hdd2), "HDD 2")
        cls.loc1, cls.loc2 = l1["id"], l2["id"]
        cls.core.config.update(lambda d: d["category_locations"].update(videos=cls.loc2))
        cls.core.start()
        assert cls.core.server_state["running"], cls.core.server_state
        pairing = cls.core.create_pairing()
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(pairing["uri"]).query))
        cls.q = q
        cls.phone = PhoneClient("127.0.0.1", int(q["p"]), q["fp"])
        st, creds, _ = cls.phone.call("POST", "/api/v1/pair", {"token": q["t"], "device_name": "Test: Pixel/9?",
                                                              "model": "Pixel 9", "os": "Android 16"})
        assert st == 200, creds
        cls.phone.auth = f"Bearer {creds['device_id']}.{creds['device_key']}"
        cls.device_id = creds["device_id"]

    @classmethod
    def tearDownClass(cls):
        cls.core.stop()
        cls.core.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def devdir(self, hdd):
        return hdd / "Test_ Pixel_9_"

    # ------------------------------------------------------------------
    def test_01_pairing_rules(self):
        bad = PhoneClient("127.0.0.1", self.phone.port, self.phone.fp)
        st, r, _ = bad.call("POST", "/api/v1/pair", {"token": self.q["t"]})  # single use
        self.assertEqual(st, 403)
        st, r, _ = bad.call("GET", "/api/v1/status")
        self.assertEqual(st, 401)
        bad.auth = f"Bearer {self.device_id}.wrong"
        st, r, _ = bad.call("GET", "/api/v1/status")
        self.assertEqual(st, 401)
        st, r, _ = self.phone.call("GET", "/api/v1/status")
        self.assertEqual(st, 200, r)
        bad.fp = "0" * 64
        with self.assertRaises(AssertionError):
            bad.call("GET", "/api/v1/hello")

    def test_02_upload_resume_and_incremental(self):
        st, r, _ = self.phone.call("POST", "/api/v1/session/start", {"replace_videos": True})
        self.assertEqual(st, 200, r)
        data = os.urandom(3_000_000)
        r, sha = self.phone.upload("primary/DCIM/Camera/IMG_0001.jpg", "photos", data, split=1_234_567)
        self.assertEqual(r["status"], "stored")
        f = self.devdir(self.hdd1) / "Photos/DCIM/Camera/IMG_0001.jpg"
        self.assertEqual(f.read_bytes(), data)
        self.assertEqual(int(f.stat().st_mtime), 1_700_000_000)
        # second run: nothing to send
        status, _ = self.phone.upload("primary/DCIM/Camera/IMG_0001.jpg", "photos", data)
        self.assertEqual(status, "have")
        # moved on the phone -> recognised by hash, no upload, hard-linked
        status, _ = self.phone.upload("primary/Pictures/Moved/IMG_0001.jpg", "photos", data)
        self.assertEqual(status, "have")
        self.assertTrue((self.devdir(self.hdd1) / "Photos/Pictures/Moved/IMG_0001.jpg").exists())
        st, r, _ = self.phone.call("POST", "/api/v1/session/finish",
                                   {"status": "ok", "stats": {"uploaded_files": 1, "uploaded_bytes": len(data)}})
        self.assertEqual(st, 200)
        dev = [d for d in self.core.list_devices() if d["id"] == self.device_id][0]
        self.assertIsNotNone(dev["last_backup_finished"])

    @unittest.skipIf(os.name == "nt", "Windows doesn't wake a thread that waits for data")
    def test_02_upload_goes_on_after_a_lost_connection(self):
        sent = (2 << 20) + 12_345
        for how in ("create", "status", "data"):
            with self.subTest(how):
                path, data = f"primary/DCIM/lost {how}.jpg", os.urandom(5 << 20)
                announce, uid, old = lost_connection(self.phone, path, "photos", data, sent)
                at, started = 0, time.time()
                if how == "create":  # the next backup
                    at = self.phone.call("POST", "/api/v1/uploads", announce)[1]["offset"]
                elif how == "status":  # the same backup tries again
                    at = self.phone.call("GET", f"/api/v1/uploads/{uid}")[1]["offset"]
                else:  # sends without asking: is told where to go on
                    st, r, _ = self.phone.call("PUT", f"/api/v1/uploads/{uid}", raw=b"xx", headers={"X-Upload-Offset": "1"})
                    self.assertEqual((st, r["error"]), (409, "offset_mismatch"))
                    at = r["offset"]
                self.assertIn(at, range(sent - (1 << 20), sent + 1))  # at most 1 MB is sent again
                with contextlib.suppress(OSError):  # the old connection wakes up: too late
                    old.send(b"old" * 1000)
                st, r, _ = self.phone.call("PUT", f"/api/v1/uploads/{uid}", raw=data[at:], headers={"X-Upload-Offset": str(at)})
                self.assertEqual((st, r), (200, {"offset": len(data)}))
                self.assertEqual(self.phone.call("POST", f"/api/v1/uploads/{uid}/complete", {})[0], 200)
                self.assertLess(time.time() - started, 5)
                row = self.core.db.one("SELECT * FROM files WHERE path=?", (path,))
                self.assertEqual((self.hdd1 / row["rel_path"]).read_bytes(), data)
                self.assertFalse(self.core._receiving)
                old.close()

    def test_02_another_phone_cannot_end_an_upload(self):
        data = os.urandom(3 << 20)
        _, uid, old = lost_connection(self.phone, "primary/DCIM/mine.jpg", "photos", data, 1 << 20)
        other = self.pair_phone("Other")
        other = other[0] if isinstance(other, tuple) else other
        for method in ("GET", "PUT"):
            self.assertEqual(other.call(method, f"/api/v1/uploads/{uid}", headers={"X-Upload-Offset": "0"})[0], 404)
        old.send(data[1 << 20:])  # still goes on
        r = old.getresponse()
        self.assertEqual((r.status, json.loads(r.read())), (200, {"offset": len(data)}))
        self.assertEqual(self.phone.call("POST", f"/api/v1/uploads/{uid}/complete", {})[0], 200)
        old.close()

    def test_03_versions_and_snapshots(self):
        p = "primary/Documents/notes.txt"
        self.phone.upload(p, "files", b"version one")
        self.phone.upload(p, "files", b"version two")
        cur = self.devdir(self.hdd1) / "Files/Documents/notes.txt"
        self.assertEqual(cur.read_bytes(), b"version two")
        old = list((self.devdir(self.hdd1) / ".versions/Files/Documents").glob("notes (*).txt"))
        self.assertEqual(len(old), 1)
        self.assertEqual(old[0].read_bytes(), b"version one")
        self.phone.upload("exports/sms.xml", "messages", b"<smses count='1'/>")
        time.sleep(1.1)
        self.phone.upload("exports/sms.xml", "messages", b"<smses count='2'/>")
        snaps = sorted((self.devdir(self.hdd1) / "Messages").glob("sms *.xml"))
        self.assertEqual(len(snaps), 2, snaps)
        status, _ = self.phone.upload("exports/sms.xml", "messages", b"<smses count='2'/>")
        self.assertEqual(status, "have")

    def test_04_corruption_detected(self):
        data = b"a" * 1000
        sha = hashlib.sha256(b"something else").hexdigest()
        st, up, _ = self.phone.call("POST", "/api/v1/uploads", {"path": "primary/x.bin", "category": "files",
                                                               "size": 1000, "mtime": 1, "sha256": sha})
        self.phone.call("PUT", f"/api/v1/uploads/{up['id']}", raw=data, headers={"X-Upload-Offset": "0"})
        st, r, _ = self.phone.call("POST", f"/api/v1/uploads/{up['id']}/complete", {})
        self.assertEqual(st, 422)
        self.assertFalse((self.devdir(self.hdd1) / "Files/x.bin").exists())

    def test_05_offline_drive_fallback_and_mirror(self):
        marker = self.hdd2 / MARKER
        saved = marker.read_text()
        marker.unlink()  # simulate the video HDD being unplugged
        try:
            r, _ = self.phone.upload("primary/Movies/clip.mkv", "videos", os.urandom(50_000))
            self.assertTrue((self.devdir(self.hdd1) / "Videos/Movies/clip.mkv").exists())
        finally:
            marker.write_text(saved)
        l3 = self.core.storage.add_location(str(self.hdd3), "Mirror")
        self.core.config.update(lambda d: d.__setitem__("mirror_location", l3["id"]))
        self.core.mirror.wake.set()
        target = self.devdir(self.hdd3) / "Photos/DCIM/Camera/IMG_0001.jpg"
        for _ in range(50):
            if target.exists():
                break
            time.sleep(0.2)
        self.assertTrue(target.exists(), f"mirror copy missing: {self.core.mirror.status}")

    def test_06_discovery(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(3)
        s.sendto(json.dumps({"t": "homebound-discover", "server_id": self.q["id"]}).encode(),
                 ("127.0.0.1", int(self.q["dp"])))
        data, addr = s.recvfrom(2048)
        s.close()
        msg = json.loads(data)
        self.assertEqual(msg["t"], "homebound-here")
        self.assertEqual(msg["port"], self.phone.port)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not installed")
    def test_07_4k_video_downscale_roundtrip(self):
        src = self.tmp / "VID_4K.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30:d=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:d=3", "-c:v", "libx264", "-preset", "ultrafast",
                        "-crf", "10", "-c:a", "aac", "-metadata", "creation_time=2026-07-01T10:00:00Z",
                        str(src)], check=True)
        rotated = self.tmp / "VID_4K_rot.mp4"  # phone-style portrait video: landscape frames + rotation flag
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-display_rotation", "90", "-i", str(src), "-c", "copy",
                        "-map_metadata", "0", str(rotated)], check=True)
        data = rotated.read_bytes()
        phone_path = "primary/DCIM/Camera/VID_4K.mp4"
        r, sha = self.phone.upload(phone_path, "videos", data)
        self.assertTrue(r["transcode"])
        self.assertTrue((self.devdir(self.hdd2) / "Videos/DCIM/Camera/VID_4K.mp4").exists())  # assigned drive
        items = []
        for _ in range(240):
            st, res, _ = self.phone.call("GET", "/api/v1/transcodes")
            items = res["items"]
            if items or (res["pending"] == 0 and not items):
                break
            time.sleep(0.5)
        job = self.core.db.one("SELECT * FROM transcodes WHERE orig_sha256=?", (sha,))
        self.assertTrue(items, f"no transcode result: {dict(job)}")
        item = items[0]
        # download in two parts (resume with Range)
        st, part1, _ = self.phone.call("GET", f"/api/v1/transcodes/{sha}/download", headers={"Range": "bytes=0-"})
        self.assertEqual(st, 200)
        st, part2, resp = self.phone.call("GET", f"/api/v1/transcodes/{sha}/download",
                                          headers={"Range": "bytes=1000-"})
        self.assertEqual(st, 206)
        blob = part1[:1000] + part2
        self.assertEqual(hashlib.sha256(blob).hexdigest(), item["out_sha256"])
        small = self.tmp / "small.mp4"
        small.write_bytes(blob)
        out = json.loads(subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                                         "-show_format", str(small)], capture_output=True, text=True).stdout)
        v = [s for s in out["streams"] if s["codec_type"] == "video"][0]
        self.assertEqual((v["width"], v["height"]), (1920, 1080))
        rot = [sd for sd in v.get("side_data_list", []) if sd.get("side_data_type") == "Display Matrix"]
        self.assertTrue(rot and abs(rot[0].get("rotation", 0)) == 90, f"rotation lost: {v.get('side_data_list')}")
        self.assertTrue(any(s["codec_type"] == "audio" for s in out["streams"]))
        self.assertIn("creation_time", out["format"].get("tags", {}))
        self.assertLess(len(blob), len(data))
        # phone replaced its copy
        st, r, _ = self.phone.call("POST", f"/api/v1/transcodes/{sha}/replaced", {})
        self.assertEqual(st, 200)
        job = self.core.db.one("SELECT * FROM transcodes WHERE orig_sha256=?", (sha,))
        self.assertEqual(job["state"], "delivered")
        # the small copy is kept on the PC so a new phone can be restored with it
        self.assertTrue(self.core.storage.abs_path(job["location_id"], job["out_rel"]).exists())
        type(self).small_video = (phone_path, item["out_sha256"], blob)
        # after a phone reinstall the small file is recognised, original stays untouched
        status, _ = self.phone.upload(phone_path, "videos", blob)
        self.assertEqual(status, "have")
        orig = self.devdir(self.hdd2) / "Videos/DCIM/Camera/VID_4K.mp4"
        self.assertEqual(hashlib.sha256(orig.read_bytes()).hexdigest(), sha)

    # ------------------------------------------------------------------ restore
    def pair_phone(self, name, restore=False):
        p = self.core.create_pairing(restore=restore)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(p["uri"]).query))
        c = PhoneClient("127.0.0.1", int(q["p"]), q["fp"])
        st, creds, _ = c.call("POST", "/api/v1/pair", {"token": q["t"], "device_name": name})
        self.assertEqual(st, 200, creds)
        c.auth = f"Bearer {creds['device_id']}.{creds['device_key']}"
        return c, creds["device_id"]

    def manifest(self, client, source, cats, limit=2000):
        items, after = [], ""
        while True:
            qs = urllib.parse.urlencode({"categories": ",".join(cats), "after": after, "limit": limit})
            st, page, _ = client.call("GET", f"/api/v1/restore/{source}/manifest?{qs}")
            self.assertEqual(st, 200, page)
            items += page["items"]
            if not page["next"]:
                return items
            after = page["next"]

    def test_08_restore_to_new_phone(self):
        new, new_id = self.pair_phone("New Phone")
        # not allowed yet: sees only itself
        st, r, _ = new.call("GET", "/api/v1/restore/sources")
        self.assertEqual(st, 200, r)
        old = [s for s in r["sources"] if s["id"] == self.device_id][0]
        self.assertFalse(old["allowed"])
        self.assertEqual(old["categories"], {})
        st, r, _ = new.call("GET", f"/api/v1/restore/{self.device_id}/manifest")
        self.assertEqual(st, 403)
        st, r, _ = new.call("GET", f"/api/v1/restore/{self.device_id}/file?path=primary/DCIM/Camera/IMG_0001.jpg")
        self.assertEqual(st, 403)

        self.core.set_restore_access(new_id, True)
        st, r, _ = new.call("GET", "/api/v1/restore/sources")
        old = [s for s in r["sources"] if s["id"] == self.device_id][0]
        self.assertTrue(old["allowed"])
        self.assertIn("photos", old["categories"])

        cats = ["photos", "videos", "files", "messages"]
        items = self.manifest(new, self.device_id, cats)
        paged = self.manifest(new, self.device_id, cats, limit=1)
        self.assertEqual([i["path"] for i in items], [i["path"] for i in paged])
        by_path = {i["path"]: i for i in items}
        self.assertIn("primary/DCIM/Camera/IMG_0001.jpg", by_path)
        self.assertIn("exports/sms.xml", by_path)
        self.assertNotIn("primary/x.bin", by_path)  # the corrupted upload never made it

        # files deleted on the old phone (e.g. to free up space) are only restored when asked for
        self.phone.upload("primary/Pictures/Old/IMG_0000.jpg", "photos", b"old photo")
        st, r, _ = self.phone.call("POST", "/api/v1/files/deleted", {"paths": ["primary/Pictures/Old/IMG_0000.jpg"]})
        self.assertEqual(r["marked"], 1)
        self.assertNotIn("primary/Pictures/Old/IMG_0000.jpg", [i["path"] for i in self.manifest(new, self.device_id, cats)])
        st, page, _ = new.call("GET", f"/api/v1/restore/{self.device_id}/manifest?categories=photos&deleted=1")
        self.assertIn("primary/Pictures/Old/IMG_0000.jpg", [i["path"] for i in page["items"]])
        st, r, _ = new.call("GET", "/api/v1/restore/sources")
        old = [s for s in r["sources"] if s["id"] == self.device_id][0]
        self.assertEqual(old["categories"]["photos"]["deleted_files"], 1)

        # download (and resume) a photo
        photo = by_path["primary/DCIM/Camera/IMG_0001.jpg"]
        q = urllib.parse.quote(photo["path"])
        st, whole, _ = new.call("GET", f"/api/v1/restore/{self.device_id}/file?path={q}")
        self.assertEqual(st, 200)
        self.assertEqual(hashlib.sha256(whole).hexdigest(), photo["sha256"])
        st, tail, _ = new.call("GET", f"/api/v1/restore/{self.device_id}/file?path={q}", headers={"Range": "bytes=100-"})
        self.assertEqual(st, 206)
        self.assertEqual(whole[100:], tail)
        st, r, _ = new.call("GET", f"/api/v1/restore/{self.device_id}/file?path=primary/../../etc/passwd")
        self.assertEqual(st, 404)

        # the new phone's first backup recognises restored files: nothing is uploaded again
        status, _ = new.upload("primary/DCIM/Camera/IMG_0001.jpg", "photos", whole)
        self.assertEqual(status, "have")
        self.assertTrue((self.hdd1 / "New Phone/Photos/DCIM/Camera/IMG_0001.jpg").exists())

        small = getattr(type(self), "small_video", None)
        if small:  # the phone-sized copy from test_07
            path, out_sha, blob = small
            video = by_path[path]
            self.assertEqual(video["small"]["sha256"], out_sha)
            self.assertTrue(video["small"]["available"])
            st, got, _ = new.call("GET", f"/api/v1/restore/{self.device_id}/file?path={urllib.parse.quote(path)}&small=1")
            self.assertEqual(st, 200)
            self.assertEqual(hashlib.sha256(got).hexdigest(), out_sha)
            status, _ = new.upload(path, "videos", got)
            self.assertEqual(status, "have")
            row = self.core.db.one("SELECT * FROM files WHERE device_id=? AND path=?", (new_id, path))
            self.assertEqual(row["sha256"], video["sha256"])  # the 4K original is filed under the new phone
            job = self.core.db.one("SELECT state FROM transcodes WHERE device_id=? AND orig_sha256=?",
                                   (new_id, video["sha256"]))
            self.assertEqual(job["state"], "delivered")  # never transcoded or swapped again

        # a pairing code made for a replacement phone grants restore access right away
        _, third = self.pair_phone("Third Phone", restore=True)
        self.assertEqual(self.core.db.one("SELECT restore_access FROM devices WHERE id=?", (third,))[0], 1)

    def test_09_admin_page(self):
        import base64
        from homebound.web import set_password
        port = free_port()
        set_password(self.core, "correct horse battery")
        self.core.config.update(lambda d: d["web_admin"].update(port=port))
        self.core.start_admin()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE

        def req(method, path, body=None, password="correct horse battery", csrf=True):
            c = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=30)
            h = {}
            if password is not None:
                h["Authorization"] = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()
            if csrf:
                h["X-Homebound"] = "1"
            data = json.dumps(body).encode() if body is not None else None
            if data:
                h["Content-Type"] = "application/json"
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            payload = r.read()
            c.close()
            return r.status, payload

        self.assertEqual(req("GET", "/", password=None)[0], 401)
        self.assertEqual(req("GET", "/", password="wrong")[0], 401)
        st, page = req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"Pair a phone", page)
        st, state = req("GET", "/api/state")
        state = json.loads(state)
        self.assertIn(self.device_id, [d["id"] for d in state["devices"]])
        self.assertEqual(len(state["locations"]), 3)
        self.assertFalse(state["alpha"]["accepted"])  # the notice is shown until it is accepted
        self.assertIn("own risk", " ".join(state["alpha"]["text"]))
        self.assertEqual(req("POST", "/api/accept-alpha", {})[0], 200)
        self.assertTrue(json.loads(req("GET", "/api/state")[1])["alpha"]["accepted"])
        self.assertEqual(req("POST", "/api/pair", {}, csrf=False)[0], 403)
        st, p = req("POST", "/api/pair", {"restore": True})
        p = json.loads(p)
        self.assertEqual(st, 200, p)
        self.assertTrue(p["uri"].startswith("homebound://pair?"))
        try:
            import segno  # noqa: F401  (bundled in the Flatpak and the TrueNAS image)
            self.assertIn("<svg", p["svg"])
        except ImportError:
            self.assertEqual(p["svg"], "")
        st, _ = req("POST", f"/api/devices/{self.device_id}/restore-access", {"allowed": True})
        self.assertEqual(st, 200)
        self.assertEqual(self.core.db.one("SELECT restore_access FROM devices WHERE id=?", (self.device_id,))[0], 1)
        st, b = req("GET", "/api/browse?path=" + urllib.parse.quote(str(self.tmp)))
        self.assertIn("hdd1", json.loads(b)["dirs"])
        st, _ = req("POST", "/api/settings", {"transcode": {"keep_small_copies": False, "encoder": "bogus"}})
        self.assertEqual(st, 200)
        tc = self.core.config.transcode()
        self.assertFalse(tc["keep_small_copies"])
        self.assertEqual(tc["encoder"], "cpu")  # invalid values are ignored
        self.assertIn("checked in the last 30 days", state["check"]["summary"])
        self.assertEqual(req("POST", "/api/check", {})[0], 200)
        for _ in range(100):
            if any(e["message"].startswith("Backup check finished") for e in self.core.events.recent(20)):
                break
            time.sleep(0.1)
        else:
            self.fail("“Check now” did nothing")


if __name__ == "__main__":
    unittest.main(verbosity=2)
