"""Warnings when backups stop: phones that stay away, drives that are full or unplugged.  Runs the real server.

    python -m unittest tests/test_alerts.py -v      (from the linux/ folder)
"""

import contextlib
import io
import sys
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_e2e  # noqa: E402
from homebound import storage  # noqa: E402
from homebound.alerts import DAY, Alerts  # noqa: E402
from homebound.core import HomeboundCore  # noqa: E402
from homebound.storage import MARKER  # noqa: E402

Usage = namedtuple("Usage", "total used free")
GB = 10 ** 9


class Warnings(unittest.TestCase):
    setUpClass = classmethod(test_e2e.EndToEnd.setUpClass.__func__)
    tearDownClass = classmethod(test_e2e.EndToEnd.tearDownClass.__func__)

    def setUp(self):
        core = self.core
        core.db.execute("DELETE FROM meta WHERE key='alerts'")
        core.db.execute("UPDATE devices SET paired_at=?, last_backup_ok=NULL, last_backup_finished=NULL, "
                        "last_backup_status=NULL", (time.time(),))
        core.active_sessions.clear()
        core.config.update(lambda d: d.update(mirror_location=None, warn_after_days=7, min_free_gb=0))
        self.told = []
        self.new_alerts()

    def new_alerts(self, awake=DAY):
        """As after a restart of the PC, `awake` seconds ago.  The server's own thread stays out of the way."""
        self.a = Alerts(self.core)
        self.a._awake_since -= awake
        self.a.listeners.append(lambda alert, on: self.told.append((alert["id"], on)))
        self.core.alerts = mock.Mock(wraps=self.a, due=False, look=lambda: None)

    def look(self):
        self.a.look()
        return [x["id"].partition(":")[0] for x in self.a.current()]

    def last_ok(self, days, **more):
        for k, v in {"last_backup_ok": time.time() - days * DAY, "paired_at": 1, **more}.items():
            self.core.db.execute(f"UPDATE devices SET {k}=? WHERE id=?", (v, self.device_id))

    def later(self, days):
        """Pretend that the known problems began, and were told, earlier."""
        for k in self.a._known.values():
            k["since"] = k["since"] and k["since"] - days * DAY
            k["told"] = k["told"] and k["told"] - days * DAY

    @contextlib.contextmanager
    def unplugged(self, folder):
        (folder / MARKER).rename(folder / "away")
        try:
            yield
        finally:
            (folder / "away").rename(folder / MARKER)

    def disk(self, **free):
        """Pretend that drives have this much room, by folder name."""
        real = storage.shutil.disk_usage

        def usage(p):
            for name, gb in free.items():
                if str(p).startswith(str(getattr(self, name).resolve())):
                    return Usage(1000 * GB, 0, int(gb * GB))
            return real(p)
        return mock.patch.object(storage.shutil, "disk_usage", usage)

    # ------------------------------------------------------------- phones
    def test_phone_stays_away(self):
        self.last_ok(6)
        self.assertEqual(self.look(), [])
        self.last_ok(9, last_seen=time.time() - 9 * DAY)
        self.assertEqual(self.look(), ["phone"])
        a = self.a.current()[0]
        self.assertIn("for 9 days", a["title"])
        self.assertIn("hasn't seen it for 9 days", a["text"])
        self.assertTrue(any(a["title"] in e["message"] and e["level"] == "warning" for e in self.core.events.recent(5)))
        self.look()
        self.assertEqual(len(self.told), 1)      # told once ...
        self.new_alerts(awake=0)
        self.assertEqual(self.look(), ["phone"])  # ... shown after a restart, but not told again
        self.assertEqual(len(self.told), 1)
        self.new_alerts()
        self.later(8)
        self.look()
        self.assertEqual(len(self.told), 2)      # a reminder after a week
        self.phone.call("POST", "/api/v1/session/start", {})
        self.phone.call("POST", "/api/v1/session/finish", {"status": "ok", "stats": {}})
        self.assertEqual(self.look(), [])
        self.assertEqual(self.told[-1][1], False)  # the pop-up is taken away

    def test_failed_backups_do_not_count(self):
        self.last_ok(9)
        self.phone.call("POST", "/api/v1/session/start", {})
        self.phone.call("POST", "/api/v1/session/finish", {"status": "error: No room", "stats": {}})
        self.assertEqual(self.look(), ["phone"])
        self.assertIn("doesn't finish. Last time: No room", self.a.current()[0]["text"])

    def test_phone_connects_without_backing_up(self):
        self.last_ok(9, last_seen=time.time())
        self.look()
        self.assertIn("does connect", self.a.current()[0]["text"])
        self.last_ok(9, last_backup_ok=None, paired_at=time.time() - 9 * DAY)
        self.look()
        self.assertIn("never completed", self.a.current()[0]["title"])

    def test_not_right_after_a_holiday(self):
        self.last_ok(20)
        self.new_alerts(awake=60)      # the PC was just switched on
        self.assertEqual(self.look(), [])
        self.new_alerts()
        self.a._last_look -= 20 * DAY  # or was asleep all the time
        self.assertEqual(self.look(), [])
        self.a._awake_since -= DAY
        self.assertEqual(self.look(), ["phone"])

    def test_not_during_a_long_backup_and_not_when_off(self):
        self.last_ok(9)
        self.core.active_sessions[self.device_id] = {"started": 0, "touched": time.time()}
        self.assertEqual(self.look(), [])
        self.core.active_sessions.clear()
        self.core.config.update(lambda d: d.update(warn_after_days=0))
        self.assertEqual(self.look(), [])

    # ------------------------------------------------------------- drives
    def test_no_drive_connected(self):
        drives = [d for d in (self.hdd1, self.hdd2, self.hdd3) if (d / MARKER).exists()]
        with contextlib.ExitStack() as s:
            for d in drives:
                s.enter_context(self.unplugged(d))
            self.new_alerts(awake=60)
            self.assertEqual(self.look(), [])      # drives may need a moment after the start
            self.new_alerts()
            self.assertEqual(self.look(), ["offline"])
            self.assertEqual(self.a.current()[0]["level"], "error")
            st, r, _ = self.phone.call("POST", "/api/v1/session/start", {})
            self.assertEqual(st, 200)
            self.assertEqual([w["id"] for w in r["warnings"]], ["offline"])  # the phone hears about it
            self.assertEqual(r["warn_after_days"], 7)
        self.assertEqual(self.look(), [])

    def test_one_drive_unplugged_for_a_day(self):
        with self.unplugged(self.hdd1):
            self.assertEqual(self.look(), [])
            self.later(1.1)
            self.assertEqual(self.look(), ["drive"])
        self.assertEqual(self.look(), [])
        with self.unplugged(self.hdd1):            # comes and goes: no second pop-up on the same day
            self.look()
        self.assertEqual([on for _, on in self.told], [True, False])

    def test_full_drives(self):
        locations = [l for l in self.core.storage.locations() if l["path"] == str(self.hdd1.resolve())]
        saved = self.core.config.get("locations")
        self.core.config.update(lambda d: d.update(locations=locations, min_free_gb=5))
        try:
            with self.disk(hdd1=100):
                self.assertEqual(self.look(), [])
            with self.disk(hdd1=12):
                self.assertEqual(self.look(), ["low"])
                self.assertIn("another 7.0 GB", self.a.current()[0]["text"])
            with self.disk(hdd1=5):
                self.assertEqual(self.look(), ["full"])
            self.core.config.update(lambda d: d.update(locations=[]))
            self.assertEqual(self.look(), ["no-drive"])
        finally:
            self.core.config.update(lambda d: d.update(locations=saved))

    def test_mirror_full_then_unplugged(self):
        loc = next((l for l in self.core.storage.locations() if l["path"] == str(self.hdd3.resolve())), None) \
            or self.core.storage.add_location(str(self.hdd3), "Mirror")
        self.core.config.update(lambda d: d.update(mirror_location=loc["id"], min_free_gb=5))
        with self.disk(hdd1=500, hdd2=500, hdd3=5):
            self.phone.upload("primary/DCIM/mirror me.jpg", "photos", b"m" * 1000)
            self.core.mirror.wake.set()
            for _ in range(100):
                if self.core.mirror.status["full"]:
                    break
                time.sleep(0.05)
            self.assertEqual(self.look(), ["mirror-full"])
            self.assertIn("no second copy yet", self.a.current()[0]["text"])
            with self.unplugged(self.hdd3):
                self.assertEqual(self.look(), [])
                self.later(7.1)
                self.assertEqual(self.look(), ["mirror"])
        with self.disk(hdd1=500, hdd2=500, hdd3=500):
            self.core.mirror.wake.set()
            for _ in range(100):
                if not self.core.db.one("SELECT 1 FROM files WHERE mirrored=0"):
                    break
                time.sleep(0.05)
            time.sleep(0.2)
            self.assertFalse(self.core.mirror.status["full"])
            self.assertEqual(self.look(), [])

    def test_mirror_does_not_take_files(self):
        loc = next((l for l in self.core.storage.locations() if l["path"] == str(self.hdd3.resolve())), None) \
            or self.core.storage.add_location(str(self.hdd3), "Mirror")
        self.core.config.update(lambda d: d.update(mirror_location=loc["id"]))
        with mock.patch.object(storage.shutil, "copy2", side_effect=OSError("Read-only file system")):
            self.phone.upload("primary/DCIM/refused.jpg", "photos", b"r" * 1000)
            self.core.mirror.wake.set()
            for _ in range(100):
                if self.core.mirror.status["failed"]:
                    break
                time.sleep(0.05)
        self.assertEqual(self.look(), [])
        self.later(1.1)
        self.assertEqual(self.look(), ["mirror-failed"])
        self.assertIn("Read-only file system", self.a.current()[0]["text"])
        self.core.mirror.requeue_failed()
        for _ in range(100):
            if not self.core.mirror.status["failed"]:
                break
            time.sleep(0.05)
        self.assertEqual(self.look(), [])

    # -------------------------------------------------------------- rest
    def test_command_line_shows_it(self):
        from homebound.cli import cmd_status
        self.last_ok(9)
        self.look()
        out = io.StringIO()
        core = mock.Mock(wraps=self.core, alerts=Alerts(self.core), config=self.core.config, storage=self.core.storage)
        with contextlib.redirect_stdout(out):
            cmd_status(core, None)
        self.assertIn("! Test", out.getvalue())
        self.assertIn("for 9 days", out.getvalue())

    def test_update_from_an_older_version(self):
        import tempfile
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            core = HomeboundCore(Path(tmp))
            core.db.execute("INSERT INTO devices(id, name, folder, key_hash, paired_at, last_backup_finished) "
                            "VALUES ('d', 'Old', 'Old', 'x', 1, 5)")
            core.db.execute("ALTER TABLE devices DROP COLUMN last_backup_ok")
            core.db.close()
            core = HomeboundCore(Path(tmp))
            self.assertEqual(core.db.one("SELECT last_backup_ok AS t FROM devices")["t"], 5)
            core.db.close()


if __name__ == "__main__":
    unittest.main()
