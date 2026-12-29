"""When an app is due, how often devices are looked at, and re-signing a device's apps together."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from resigner import accounts, config, store
from resigner.jobs import Jobs
from resigner.server import App
from resigner.watcher import DUE_INTERVAL, IDLE_INTERVAL, Watcher

from .support import ROOT, UDID, UDID2, Fresh
from .test_usb import QuietHealth

STUBS = ROOT / "tests" / "stubs"
DAY = 86400


class DueRule(Fresh):
    def test_it_is_the_same_rule_as_the_one_scripts_refresh_sh_applies(self):
        """refresh.sh re-signs at 'whole days left <= RENEW_BEFORE_DAYS'; the page and the timer must agree."""
        now = int(time.time())
        for days in range(1, config.MAX_RENEW_BEFORE_DAYS + 1):
            config.update({"RENEW_BEFORE_DAYS": days})
            for offset in (-3600, 0, 600, DAY - 1, DAY, 2 * DAY + 5, 3 * DAY, 4 * DAY + 100, 5 * DAY + 100, 6 * DAY + 600):
                expiry = now + offset
                bash = subprocess.run(["bash", "-c", f"(( ( {expiry} - {now} ) / 86400 <= {days} ))"]).returncode == 0
                with self.subTest(days=days, offset=offset):
                    self.assertEqual(config.is_due(expiry, now), bash)

    def test_no_signature_on_record_is_due(self):
        self.assertTrue(config.is_due(0))
        self.assertTrue(config.is_due(None))

    def test_five_days_means_every_day_and_a_fresh_signature_is_not_due_at_once(self):
        config.update({"RENEW_BEFORE_DAYS": config.MAX_RENEW_BEFORE_DAYS})
        now = time.time()
        fresh = now + 7 * DAY - 600                      # what a run records
        self.assertFalse(config.is_due(fresh, now))
        self.assertFalse(config.is_due(fresh, now + 3600))
        self.assertTrue(config.is_due(fresh, now + DAY + 700))   # a day later


class CheckSetting(Fresh):
    def setUp(self):
        super().setUp()
        self.api = App(Jobs(on_done=lambda: None), QuietHealth(), None)
        self.post = self.api.routes()["/api/settings"]

    def test_by_default_devices_are_looked_at_every_five_minutes_and_apps_re_signed_together(self):
        c = self.api.state()["config"]
        self.assertEqual((c["check_minutes"], c["resign_together"]), (5, True))

    def test_the_interval_and_the_together_switch_are_saved(self):
        self.post({"check_minutes": 15, "resign_together": False})
        c = self.api.state()["config"]
        self.assertEqual((c["check_minutes"], c["resign_together"]), (15, False))
        self.assertEqual(config.check_minutes(), 15)

    def test_an_interval_outside_the_range_is_refused(self):
        for minutes in (0, -5, config.MAX_CHECK_MINUTES + 1):
            with self.subTest(minutes=minutes), self.assertRaises(ValueError):
                self.post({"check_minutes": minutes})
        self.assertEqual(config.check_minutes(), 5)

    def test_a_saved_value_that_is_nonsense_falls_back_to_the_default(self):
        config.update({"CHECK_MINUTES": "soon"})
        self.assertEqual(config.check_minutes(), 5)
        config.update({"CHECK_MINUTES": "9999"})
        self.assertEqual(config.check_minutes(), config.MAX_CHECK_MINUTES)

    def test_the_state_gives_the_page_the_range(self):
        self.assertEqual(self.api.state()["config"]["check_minutes_range"], [config.MIN_CHECK_MINUTES, config.MAX_CHECK_MINUTES])


class Timer(Fresh):
    def setUp(self):
        super().setUp()
        self.udid = self.device()
        self.app_id = self.app("com.example.app", "App")
        self.watcher = Watcher(mock.Mock(), mock.Mock())

    def expire_in(self, seconds):
        state = Path(config.APPS) / self.app_id / "state" / self.udid
        state.mkdir(parents=True, exist_ok=True)
        (state / "expiry").write_text(f"{int(time.time() + seconds)}\n")

    def test_when_something_is_due_it_is_retried_at_the_due_interval(self):
        self.expire_in(DAY)
        self.assertEqual(self.watcher.next_wait(), DUE_INTERVAL)

    def test_an_app_that_was_never_signed_counts_as_due(self):
        self.assertEqual(self.watcher.next_wait(), DUE_INTERVAL)

    def test_the_timer_wakes_when_the_first_signature_falls_due(self):
        config.update({"RENEW_BEFORE_DAYS": 5})
        self.expire_in(6 * DAY + 3600)                     # falls due in an hour
        wait = self.watcher.next_wait()
        self.assertAlmostEqual(wait, 3600 + 1, delta=5)

    def test_a_far_away_due_time_waits_at_most_the_idle_interval(self):
        config.update({"RENEW_BEFORE_DAYS": 1})
        self.expire_in(7 * DAY)
        self.assertEqual(self.watcher.next_wait(), IDLE_INTERVAL)

    def test_it_never_looks_more_often_than_the_check_interval(self):
        config.update({"RENEW_BEFORE_DAYS": 2, "CHECK_MINUTES": 10})
        self.expire_in(3 * DAY + 30)                       # falls due in 30 seconds
        self.assertEqual(self.watcher.next_wait(), 600)

    def test_a_long_check_interval_also_slows_the_retry(self):
        config.update({"CHECK_MINUTES": 60})
        self.assertEqual(self.watcher.next_wait(), 3600)


class Together(Fresh):
    """refresh.sh with no --app: one due app brings the other apps of the same device along."""

    def setUp(self):
        super().setUp()
        self.stub = Path(tempfile.mkdtemp(prefix="stub-"))
        (self.stub / "behaviour").mkdir()
        self.phone, self.pad = self.device(UDID, "iPhone"), self.device(UDID2, "iPad")
        self.a = accounts.save("a@example.com", "pw-a")
        accounts.verified_file(self.a, "appletv").touch()
        (self.stub / "sessions").write_text("a@example.com\n")
        self.due = self.app("com.example.due", "Due")
        self.fresh = self.app("com.example.fresh", "Fresh")
        self.other = self.app("com.example.other", "Other")
        for app_id, udids in ((self.due, [UDID]), (self.fresh, [UDID]), (self.other, [UDID2])):
            meta = Path(config.APPS) / app_id / "meta.env"
            lines = [l for l in meta.read_text().splitlines() if not l.startswith("DEVICES=")]
            meta.write_text("\n".join(lines + [f"DEVICES='{' '.join(udids)}'"]) + "\n")
        self.set_expiry(self.due, UDID, DAY)
        self.set_expiry(self.fresh, UDID, 6 * DAY)
        self.set_expiry(self.other, UDID2, 6 * DAY)

    def set_expiry(self, app_id, udid, seconds):
        state = Path(config.APPS) / app_id / "state" / udid
        state.mkdir(parents=True, exist_ok=True)
        (state / "expiry").write_text(f"{int(time.time() + seconds)}\n")

    def signed(self):
        try:
            return sorted(c.split("|")[4] + " " + c.split("|")[1] for c in (self.stub / "calls").read_text().splitlines())
        except FileNotFoundError:
            return []

    def run_all(self, *flags):
        env = {**os.environ, "PATH": f"{STUBS}:{os.environ['PATH']}", "PYTHONPATH": str(ROOT),
               "DATA_DIR": config.DATA.as_posix(), "STUB_DIR": str(self.stub), "STUB_UDID": f"{UDID}\n{UDID2}",
               "STUB_BUNDLE": "x", "STUB_PKI": "/nonexistent", "TV_LOCATE_TRIES": "1", "IOS_SIGNER": "plumesign",
               "PLUME_MUXNS": "0"}
        env.pop("XDG_CONFIG_HOME", None)
        return subprocess.run(["bash", str(ROOT / "scripts" / "refresh.sh"), *flags], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=180)

    def test_by_default_every_app_on_the_device_is_signed_when_one_is_due(self):
        r = self.run_all()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.signed(), [f"{UDID} a@example.com", f"{UDID} a@example.com"])

    def test_another_device_is_left_alone(self):
        self.run_all()
        self.assertNotIn(UDID2, " ".join(self.signed()))

    def test_without_the_setting_only_the_app_that_is_due_is_signed(self):
        config.update({"RESIGN_TOGETHER": "0"})
        r = self.run_all()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.signed()), 1)

    def test_nothing_is_signed_while_nothing_is_due(self):
        self.set_expiry(self.due, UDID, 6 * DAY)
        self.assertEqual(self.run_all().returncode, 0)
        self.assertEqual(self.signed(), [])

    def test_a_recheck_never_signs(self):
        self.assertEqual(self.run_all("--recheck").returncode, 0)
        self.assertEqual(self.signed(), [])


if __name__ == "__main__":
    unittest.main()
