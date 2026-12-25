"""Tests of the live phone link: the real server, and a client that behaves like the phone.

    python -m unittest tests/test_link.py -v      (from the linux/ folder)
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_e2e import PhoneClient, free_port  # noqa: E402

from homebound.core import HomeboundCore  # noqa: E402
from homebound.link import LinkError, same_number, unique_path  # noqa: E402


def wait_for(check, what="condition", seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class LivePhone:
    """Keeps the stream open and answers like the Android app."""

    def __init__(self, client: PhoneClient):
        self.client, self.messages, self.answers, self.ended = client, [], {}, threading.Event()
        self.conn = client.conn()
        self.conn.request("GET", "/api/v1/link/stream", headers={"Authorization": client.auth})
        self.sock = self.conn.sock  # http.client forgets it once it knows the answer has no fixed length
        self.response = self.conn.getresponse()
        assert self.response.status == 200, self.response.read()
        threading.Thread(target=self._read, daemon=True).start()
        self.expect("welcome")

    def _read(self):
        try:
            while True:
                line = self.response.readline()
                if not line:
                    break
                m = json.loads(line)
                self.messages.append(m)
                answer = self.answers.get(m["type"])
                if answer:
                    self.event("reply", to=m["id"], **answer(m))
        except (OSError, ValueError, AttributeError):  # http.client, when the connection is cut
            pass
        self.ended.set()

    def event(self, type_, **fields):
        st, r, _ = self.client.call("POST", "/api/v1/link/events", {"events": [{"type": type_, **fields}]})
        assert st == 200, r

    def expect(self, type_):
        return wait_for(lambda: next((m for m in self.messages if m["type"] == type_), None), type_)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.response.close()


class PhoneLink(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="homebound-link-"))
        cls.core = HomeboundCore(cls.tmp / "home")
        cls.core.config.update(lambda d: d.update(port=free_port(), discovery_port=free_port(socket.SOCK_DGRAM)))
        cls.core.link.enabled = True
        cls.core.link.download_dir = cls.tmp / "Downloads"
        cls.seen = []
        cls.core.link.listeners.append(lambda kind, dev, data: cls.seen.append((kind, dev, dict(data))))
        cls.core.start()
        cls.a, cls.a_id = cls.pair("Pixel")
        cls.b, cls.b_id = cls.pair("Galaxy")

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

    def setUp(self):
        wait_for(lambda: not self.core.link.connected(), "the phones of the test before to be gone")
        self.seen.clear()
        self.phone = LivePhone(self.a)
        self.link = self.core.link

    def tearDown(self):
        self.phone.close()

    def kinds(self, kind):
        return [d for k, _dev, d in self.seen if k == kind]

    def test_needs_pairing_and_the_desktop_app(self):
        stranger = PhoneClient("127.0.0.1", self.a.port, self.a.fp)
        for method, path in (("GET", "stream"), ("POST", "events"), ("POST", "transfers")):
            self.assertEqual(stranger.call(method, "/api/v1/link/" + path, {})[0], 401, path)
        self.assertTrue(self.a.call("GET", "/api/v1/hello")[1]["link"])
        self.link.enabled = False
        try:
            self.assertEqual(self.b.call("GET", "/api/v1/link/stream")[0], 503)
            self.assertFalse(self.a.call("GET", "/api/v1/hello")[1]["link"])
        finally:
            self.link.enabled = True

    def test_notifications(self):
        n = {"key": "k1", "package": "org.chat", "app": "Chat", "title": "Ana", "text": "Hi",
             "time": 1_700_000_000_000, "reply": "Reply", "actions": ["Mark as read"]}
        self.phone.event("notifications", items=[n])
        s = self.link.session(self.a_id)
        self.assertEqual(s.notifications["k1"]["time"], 1_700_000_000)
        self.assertEqual(self.kinds("notification"), [])       # what was already there isn't announced again
        self.phone.event("notification", **n)
        self.assertTrue(self.kinds("notification")[0]["repeat"])
        self.phone.event("notification", **{**n, "text": "Are you home?"})
        self.assertFalse(self.kinds("notification")[1]["repeat"])
        self.link.send(self.a_id, "notification.reply", key="k1", text="Yes")
        self.assertEqual(self.phone.expect("notification.reply")["text"], "Yes")
        self.phone.event("notification.removed", key="k1")
        self.assertEqual(len(s.notifications), 0)
        for i in range(300):                                   # memory stays bounded
            s.notifications.pop("x", None)
            self.link._on_notification(s, {**n, "key": f"many{i}"})
        self.assertEqual(len(s.notifications), 200)

    def test_devices_of_the_phone(self):
        self.phone.event("battery", level=82, charging=False)
        self.phone.event("devices", items=[{"name": "Buds", "kind": "headset", "battery": 55}, {"name": "Watch", "battery": "full"},
                                           {"kind": "mouse"}, "nonsense"])
        want = [{"name": "Buds", "kind": "headset", "battery": 55}, {"name": "Watch", "kind": "", "battery": None}]
        self.assertEqual(self.link.overview()[0]["devices"], want)
        self.assertEqual(self.link.overview()[0]["battery"], 82)

    def test_result_of_a_text(self):
        self.phone.answers["sms.send"] = lambda m: {"thread": 7}
        self.assertEqual(self.link.request(self.a_id, "sms.send", number="+1555", text="Hi", key="k")["thread"], 7)
        self.assertEqual(self.phone.expect("sms.send")["key"], "k")
        self.phone.event("sms.status", state="failed", number="+1555", name=None, text="Hi", error="No signal. " * 100, extra=1)
        got = self.kinds("sms.status")[0]
        self.assertEqual((got["state"], got["number"], got["name"], got["text"]), ("failed", "+1555", "", "Hi"))
        self.assertEqual(len(got["error"]), 300)
        self.assertNotIn("extra", got)
        self.assertIs(got["picture"], False)

    def test_requests(self):
        self.phone.answers["sms.threads"] = lambda m: {"threads": [{"id": 7, "name": "Ana"}]}
        self.assertEqual(self.link.request(self.a_id, "sms.threads")["threads"][0]["id"], 7)
        self.phone.answers["files.list"] = lambda m: {"error": "Allow access to files on the phone first."}
        with self.assertRaisesRegex(LinkError, "Allow access"):
            self.link.request(self.a_id, "files.list", path="")
        with self.assertRaisesRegex(LinkError, "in time"):
            self.link.request(self.a_id, "contacts", timeout=0.2)
        wait_for(lambda: self.b_id not in self.link.connected(), "the other test's phone to be gone")
        with self.assertRaisesRegex(LinkError, "not connected"):
            self.link.request(self.b_id, "contacts")

    def test_picture_messages(self):
        photo, got = self.tmp / "R&D party.png", []
        photo.write_bytes(os.urandom(300_000))

        def take(m):
            got.append((m["number"], m["text"], m["key"], self.a.call("GET", f"/api/v1/link/transfers/{m['transfer']}")[1]))
            return {"thread": 7}
        self.phone.answers["mms.send"] = take
        self.assertEqual(self.link.send_picture(self.a_id, "+1555", "Look", "k1", photo)["thread"], 7)
        self.assertEqual(got, [("+1555", "Look", "k1", photo.read_bytes())])
        self.assertEqual({t["state"] for t in self.link.transfers.values() if t["name"] == photo.name}, {"done"})
        # the phone knows this message already: it takes nothing, and that is no error
        self.phone.answers["mms.send"] = lambda m: {"thread": 7}
        self.link.send_picture(self.a_id, "+1555", "Look", "k1", photo)
        # an app from before picture messages
        self.phone.answers["mms.send"] = lambda m: {"error": "This version of the phone app can't do that yet (mms.send)."}
        with self.assertRaisesRegex(LinkError, "can't do that yet"):
            self.link.send_picture(self.a_id, "+1555", "Look", "k2", photo)
        self.assertEqual([t["state"] for t in self.link.transfers.values() if t["name"] == photo.name], ["done", "done", "failed"])
        asked = len(self.phone.messages)
        for bad in (self.tmp, self.tmp / "missing.png"):
            with self.assertRaisesRegex(LinkError, "can't be read"):
                self.link.send_picture(self.a_id, "+1555", "", "k3", bad)
        with open(self.tmp / "big.png", "wb") as f:
            f.truncate((30 << 20) + 1)
        with self.assertRaisesRegex(LinkError, "too large"):
            self.link.send_picture(self.a_id, "+1555", "", "k4", self.tmp / "big.png")
        self.assertEqual([m for m in self.phone.messages[asked:] if m["type"] == "mms.send"], [])

        def give(m):
            return {} if self.a.call("PUT", f"/api/v1/link/transfers/{m['transfer']}", raw=m["picture"].encode())[0] == 200 else {"error": "no"}
        self.phone.answers["sms.picture"] = give
        t = self.link.fetch_picture(self.a_id, "14", "Picture.jpg")
        self.assertEqual((Path(t["path"]).parent, Path(t["path"]).read_text()), (self.link.folder(), "14"))

    def test_a_phone_cannot_answer_for_another(self):
        other = LivePhone(self.b)
        try:
            result = []

            def ask():
                try:
                    result.append(self.link.request(self.a_id, "status", timeout=1))
                except LinkError as e:
                    result.append(e)
            t = threading.Thread(target=ask)
            t.start()
            rid = self.phone.expect("status")["id"]
            other.event("reply", to=rid, fake=True)
            t.join()
            self.assertIsInstance(result[0], LinkError)
            # nor touch its files
            tid = self.a.call("POST", "/api/v1/link/transfers", {"name": "a.txt", "size": 1})[1]["id"]
            self.assertEqual(self.b.call("PUT", f"/api/v1/link/transfers/{tid}", raw=b"x")[0], 409)
        finally:
            other.close()

    def test_phone_shares_a_file(self):
        folder = self.core.link.folder()
        data = os.urandom(2_500_000)

        def share(name):
            tid = self.a.call("POST", "/api/v1/link/transfers", {"name": name, "size": len(data)})[1]["id"]
            return self.a.call("PUT", f"/api/v1/link/transfers/{tid}", raw=data)[0], tid
        self.assertEqual(share("photo.jpg")[0], 200)
        self.assertEqual((folder / "photo.jpg").read_bytes(), data)
        self.assertEqual(share("photo.jpg")[0], 200)           # never overwrites
        self.assertTrue((folder / "photo (2).jpg").exists())
        st, tid = share("../../evil/..\\passwd")               # stays inside the folder
        self.assertEqual(st, 200)
        self.assertEqual(Path(self.link.transfers[tid]["path"]).parent, folder)
        self.assertEqual(self.a.call("PUT", f"/api/v1/link/transfers/{tid}", raw=b"again")[0], 409)  # only once
        self.assertEqual([p.name for p in folder.glob("*.part")], [])
        self.assertEqual(self.kinds("transfer")[-1]["state"], "done")

    def test_interrupted_file_is_not_kept(self):
        tid = self.a.call("POST", "/api/v1/link/transfers", {"name": "half.bin", "size": 1000})[1]["id"]
        c = self.a.conn()
        c.putrequest("PUT", f"/api/v1/link/transfers/{tid}")
        c.putheader("Authorization", self.a.auth)
        c.putheader("Content-Length", "1000")
        c.endheaders()
        c.send(b"x" * 400)
        t = self.link.transfers[tid]
        wait_for(lambda: t["state"] == "active", "the transfer to start")
        c.sock.shutdown(socket.SHUT_RDWR)
        c.close()
        wait_for(lambda: t["state"] == "failed", f"the transfer to fail {t}")
        self.assertEqual([p.name for p in self.link.folder().glob("half*")], [])

    def test_fetch_and_send_files(self):
        def give(m):
            st, r, _ = self.a.call("PUT", f"/api/v1/link/transfers/{m['transfer']}", raw=b"from the phone")
            return {} if st == 200 else {"error": str(r)}
        self.phone.answers["files.get"] = give
        t = self.link.fetch_file(self.a_id, "primary/Documents/note.txt")
        self.assertEqual(Path(t["path"]).read_text(), "from the phone")

        src = self.tmp / "for the phone.txt"
        src.write_text("hello")
        t = self.link.offer_file(self.a_id, src)
        m = self.phone.expect("file")
        self.assertEqual((m["name"], m["size"]), ("for the phone.txt", 5))
        self.assertEqual(self.b.call("GET", f"/api/v1/link/transfers/{t['id']}")[0], 409)
        st, body, _ = self.a.call("GET", f"/api/v1/link/transfers/{t['id']}")
        self.assertEqual((st, body), (200, b"hello"))
        self.assertEqual(self.a.call("POST", f"/api/v1/link/transfers/{t['id']}/result", {})[0], 200)
        self.assertEqual(t["state"], "done")
        with self.assertRaises(LinkError):
            self.link.offer_file(self.a_id, self.tmp)

    def test_reconnect_replaces_and_disconnect_is_noticed(self):
        again = LivePhone(self.a)
        self.assertTrue(self.phone.ended.wait(5))              # the older connection is closed
        self.assertEqual(self.link.connected().count(self.a_id), 1)
        self.assertEqual(self.kinds("disconnected"), [])       # ... without the phone looking gone
        self.link.drop(self.a_id)
        self.assertTrue(again.ended.wait(5))
        wait_for(lambda: self.a_id not in self.link.connected(), "the phone to be gone")
        self.assertEqual(len(self.kinds("disconnected")), 1)

    def test_a_phone_that_leaves_is_noticed_quickly(self):
        self.phone.close()
        wait_for(lambda: self.a_id not in self.link.connected(), "the phone to be gone", seconds=5)
        self.assertEqual(len(self.kinds("disconnected")), 1)
        self.phone = LivePhone(self.a)

    def test_unpairing_ends_the_link(self):
        c, dev = self.pair("Old phone")
        p = LivePhone(c)
        self.core.remove_device(dev)
        self.assertTrue(p.ended.wait(5))
        self.assertEqual(c.call("GET", "/api/v1/link/stream")[0], 401)

    def test_a_file_the_phone_stopped_fetching_has_failed(self):
        big, start = self.tmp / "big.bin", time.time()
        with open(big, "wb") as f:
            f.truncate(64 << 20)
        t = self.link.offer_file(self.a_id, big)
        c = self.a.conn()
        c.request("GET", f"/api/v1/link/transfers/{t['id']}", headers={"Authorization": self.a.auth})
        self.assertEqual(len(c.getresponse().read(1000)), 1000)
        c.sock.shutdown(socket.SHUT_RDWR)
        c.close()
        wait_for(lambda: t["state"] == "failed", f"the transfer to fail {t}")
        self.assertIn("interrupted", t["error"])
        # A phone that leaves is not an error of the server.
        self.assertEqual([e for e in self.core.events.recent() if e["ts"] >= start and e["level"] == "error"], [])

    def test_a_backup_that_was_cut_off_does_not_run_forever(self):
        def active():
            return next(d["active"] for d in self.core.list_devices() if d["id"] == self.a_id)
        self.assertEqual(self.a.call("POST", "/api/v1/session/start", {})[0], 200)
        self.assertTrue(active())
        self.core.active_sessions[self.a_id]["touched"] -= 3600
        self.assertFalse(active())
        self.assertEqual(self.a.call("POST", "/api/v1/session/finish", {})[0], 200)

    def test_same_number(self):
        for a, b in (("+49 170 1234567", "0170 1234567"), ("+15550101", "15550101"), ("0049170-1234567", "+491701234567"),
                     ("+372 5123456", "5123456"), ("112", "112")):
            self.assertTrue(same_number(a, b), (a, b))
            self.assertTrue(same_number(b, a), (b, a))
        for a, b in (("+385 91 1234567", "+385 98 1234567"), ("112", "+385911234112"), ("", ""), ("", "112"),
                     ("INFO", "BANK"), ("0911234567", "0981234567")):
            self.assertFalse(same_number(a, b), (a, b))

    def test_unique_path(self):
        d = Path(tempfile.mkdtemp(dir=self.tmp))
        (d / "a.tar.gz").touch()
        self.assertEqual(unique_path(d, "a.tar.gz").name, "a.tar (2).gz")
        self.assertEqual(unique_path(d, "/etc/passwd").name, "passwd")
        self.assertEqual(unique_path(d, "..").parent, d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
