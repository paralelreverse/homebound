"""Telling the user about a new version.  GitHub is replaced by a local web server; nothing here uses the internet.

    python -m unittest tests/test_updates.py -v      (from the linux/ folder)
"""

import contextlib
import http.server
import io
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_e2e  # noqa: E402
from homebound import VERSION, updates  # noqa: E402
from homebound.updates import DAY, Updates, newest, number  # noqa: E402


def release(tag, *files, **more):
    files = files or (f"x-{tag}.apk", f"x-{tag}.flatpak", "SHA256SUMS.txt")
    return {"tag_name": tag, "draft": False, "prerelease": True, "assets": [{"name": f} for f in files], **more}


class GitHub(http.server.BaseHTTPRequestHandler):
    answer: bytes = b"[]"
    status = 200
    asked: list = []

    def do_GET(self):
        self.asked.append(dict(self.headers))
        self.send_response(self.status)
        self.end_headers()
        self.wfile.write(self.answer)

    def log_message(self, *a):
        pass


class NewVersions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_e2e.EndToEnd.setUpClass.__func__(cls)
        cls.web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()
        cls.patch = mock.patch.object(updates, "RELEASES_API", f"http://127.0.0.1:{cls.web.server_port}/releases")
        cls.patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()
        cls.web.shutdown()
        cls.web.server_close()
        test_e2e.EndToEnd.tearDownClass.__func__(cls)

    def setUp(self):
        self.core.db.execute("DELETE FROM meta WHERE key='updates'")
        self.core.config.update(lambda d: d.update(check_updates=True))
        GitHub.asked, GitHub.status = [], 200
        self.told = []
        self.restart()

    def restart(self):
        self.u = self.core.updates = Updates(self.core)
        self.u.listeners.append(self.told.append)

    def out(self, *releases):
        GitHub.answer = json.dumps(releases).encode()

    def test_numbers(self):
        self.assertEqual(number("v1.10.0"), (1, 10, 0))
        self.assertGreater(number("1.10.0"), number("1.9.9"))
        for bad in ("", None, "v1.2", "1.2.3-rc1", "1.2.3/../x", "v1.2.3\n", "latest"):
            self.assertIsNone(number(bad), bad)

    def test_which_release_counts(self):
        self.assertEqual(newest([release("v1.9.0"), release("v1.10.0"), release("v1.2.0")]), "1.10.0")
        self.assertEqual(newest([release("v2.0.0", draft=True), release("nightly"), release("v1.4.0")]), "1.4.0")
        # still being uploaded: only one of the two files is there
        self.assertEqual(newest([release("v3.0.0", "x.apk"), release("v1.4.0")]), "1.4.0")
        for odd in ([], {}, None, "x", [None, 3, {}], [{"tag_name": None}], [{"tag_name": "v9.0.0", "assets": None}]):
            self.assertIsNone(newest(odd), odd)

    def test_told_once(self):
        self.out(release("v99.1.0"), release(f"v{VERSION}"))
        self.assertTrue(self.u.check())
        self.assertEqual((self.told, self.u.available(), self.u.unseen()), (["99.1.0"], "99.1.0", True))
        self.assertTrue(self.u.page().endswith("/releases/tag/v99.1.0"))
        self.u.check()
        self.restart()
        self.u.check()
        self.assertEqual(self.told, ["99.1.0"], "told again")
        self.u.seen()
        self.restart()
        self.assertEqual((self.u.available(), self.u.unseen()), ("99.1.0", False))
        self.out(release("v99.2.0"))
        self.u.check()
        self.assertEqual((self.told, self.u.unseen()), (["99.1.0", "99.2.0"], True))
        # after the update nothing is left of it
        with mock.patch.object(updates, "VERSION", "99.2.0"):
            self.assertEqual((self.u.available(), self.u.unseen(), self.u.for_phones()), (None, False, "99.2.0"))

    def test_same_or_older(self):
        self.out(release(f"v{VERSION}"), release("v0.0.1"))
        self.assertTrue(self.u.check())
        self.assertEqual((self.told, self.u.available()), ([], None))

    def test_nothing_about_the_user_is_sent(self):
        self.out()
        self.u.check()
        self.assertEqual({k.lower(): v for k, v in GitHub.asked[0].items() if k.lower() not in ("host", "connection", "accept-encoding")},
                         {"user-agent": "Proto-link", "accept": "application/vnd.github+json"})

    def test_once_a_day(self):
        now = time.time()
        self.assertFalse(self.u.due(now), "right after the start")
        self.assertTrue(self.u.due(now + 300))
        self.out(release("v99.1.0"))
        self.u.check()
        self.assertFalse(self.u.due(now + 300))
        self.assertTrue(self.u.due(now + DAY + 300))
        self.assertTrue(self.u.due(now - 2 * DAY) is False or self.u._next <= now)
        self.core.config.update(lambda d: d.update(check_updates=False))
        self.assertFalse(self.u.due(now + 9 * DAY))
        self.assertEqual((self.u.available(), self.u.for_phones()), (None, VERSION), "switched off, but still shown")

    def test_look_doesnt_wait(self):
        self.out(release("v99.1.0"))
        self.u._next = 0
        self.u.look()
        self.u.look()  # the first one is still running or just done
        end = time.time() + 10
        while not self.told and time.time() < end:
            time.sleep(0.02)
        self.assertEqual((self.told, len(GitHub.asked)), (["99.1.0"], 1))

    def test_github_doesnt_answer(self):
        self.out(release("v99.1.0"))
        self.u.check()
        for status, answer in ((403, b'{"message": "rate limit"}'), (200, b"<html>login</html>"), (200, b'{"message": "x"}'), (200, b"[]")):
            GitHub.status, GitHub.answer = status, answer
            self.u.check()
            self.assertEqual(self.u.available(), "99.1.0")
        with mock.patch.object(updates, "RELEASES_API", "http://127.0.0.1:1/"):
            self.assertFalse(self.u.check())
        self.assertEqual(self.told, ["99.1.0"])

    def test_damaged_state(self):
        for odd in ("", "[]", "3", '{"newest": 5}', '{"newest": "x", "checked": null}'):
            self.core.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('updates', ?)", (odd,))
            self.restart()
            self.assertIsNone(self.u.available(), odd)
            self.u.due(time.time())

    def test_the_phone_and_the_command_line(self):
        start = lambda: self.phone.call("POST", "/api/v1/session/start", {})[1]["latest_version"]  # noqa: E731
        self.assertEqual(start(), VERSION)
        self.out(release("v99.1.0"))
        self.u.check()
        self.assertEqual(start(), "99.1.0")
        from homebound.cli import cmd_status
        with contextlib.redirect_stdout(io.StringIO()) as text:
            cmd_status(self.core, None)
        self.assertIn("Proto-link 99.1.0 is out: https://github.com/", text.getvalue())


if __name__ == "__main__":
    unittest.main()
