import plistlib
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from resigner import config, devices, pairing
from resigner.devices import Health, usbmuxd_answers
from resigner.jobs import Jobs
from resigner.server import App

from .support import UDID, Fresh

ERROR = "ERROR: Unable to retrieve device list!"


def completed(out="", rc=0):
    return subprocess.CompletedProcess(["idevice_id", "-l"], rc, stdout=out, stderr="")


class FakeMuxers:
    def __init__(self):
        self.restarts = 0

    def restart_usb(self):
        self.restarts += 1


class FakeJob:
    cancelled = False

    def __init__(self):
        self.lines = []

    def say(self, line):
        self.lines.append(line)


class UsbAnswers(Fresh):
    def test_a_list_means_the_service_answers(self):
        with mock.patch("subprocess.run", return_value=completed(UDID + "\n")):
            self.assertTrue(usbmuxd_answers())

    def test_an_empty_list_still_means_the_service_answers(self):
        with mock.patch("subprocess.run", return_value=completed("")):
            self.assertTrue(usbmuxd_answers())

    def test_the_error_message_means_it_does_not(self):
        with mock.patch("subprocess.run", return_value=completed(ERROR + "\n", rc=0)):
            self.assertFalse(usbmuxd_answers())

    def test_a_failing_or_hanging_tool_means_it_does_not(self):
        with mock.patch("subprocess.run", return_value=completed("", rc=1)):
            self.assertFalse(usbmuxd_answers())
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("idevice_id", 15)):
            self.assertFalse(usbmuxd_answers())
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertFalse(usbmuxd_answers())

    def test_it_asks_usbmuxd_itself_and_not_netmuxd(self):
        with mock.patch.dict("os.environ", {"USBMUXD_SOCKET_ADDRESS": "127.0.0.1:27015"}), \
                mock.patch("subprocess.run", return_value=completed()) as run:
            usbmuxd_answers()
        self.assertNotIn("USBMUXD_SOCKET_ADDRESS", run.call_args.kwargs["env"])


class SelfHeal(Fresh):
    def setUp(self):
        super().setUp()
        self.health, self.muxers, self.now = Health(), FakeMuxers(), [1000.0]
        self.health.muxers = self.muxers

    def check(self, answers):
        with mock.patch.object(devices, "usbmuxd_answers", return_value=answers), \
                mock.patch.object(devices.time, "time", side_effect=lambda: self.now[0]):
            self.health.check_usb()

    def test_a_working_service_is_left_alone(self):
        self.check(True)
        self.now[0] += 1000
        self.check(True)
        self.assertEqual(self.muxers.restarts, 0)

    def test_a_short_silence_is_not_enough(self):
        self.check(False)
        self.now[0] += devices.USB_DOWN_RESTART - 1
        self.check(False)
        self.assertEqual(self.muxers.restarts, 0)

    def test_a_service_that_stays_silent_is_restarted(self):
        self.check(False)
        self.now[0] += devices.USB_DOWN_RESTART
        self.check(False)
        self.assertEqual(self.muxers.restarts, 1)

    def test_a_service_that_comes_back_resets_the_clock(self):
        self.check(False)
        self.now[0] += devices.USB_DOWN_RESTART - 10
        self.check(True)
        self.now[0] += 20
        self.check(False)
        self.now[0] += devices.USB_DOWN_RESTART - 10
        self.check(False)
        self.assertEqual(self.muxers.restarts, 0)

    def test_restarts_are_spaced_out(self):
        self.check(False)
        self.now[0] += devices.USB_DOWN_RESTART
        self.check(False)  # restarted
        self.now[0] += devices.USB_DOWN_RESTART
        self.check(False)
        self.now[0] += devices.USB_DOWN_RESTART
        self.check(False)  # still inside the cool-down
        self.assertEqual(self.muxers.restarts, 1)
        self.now[0] += devices.USB_RESTART_COOLDOWN
        self.check(False)
        self.now[0] += devices.USB_DOWN_RESTART
        self.check(False)
        self.assertEqual(self.muxers.restarts, 2)

    def test_nothing_is_restarted_when_the_muxers_are_not_ours(self):
        self.health.muxers = None
        self.check(False)
        self.now[0] += 1000
        self.check(False)
        self.assertEqual(self.muxers.restarts, 0)


class PairingWait(Fresh):
    def wait(self, outputs, muxers=None):
        job = FakeJob()
        replies = iter(outputs)
        with mock.patch.object(pairing, "_sh", side_effect=lambda *a: (0, next(replies))), \
                mock.patch.object(pairing.time, "sleep"):
            return job, pairing._wait_for_usb(job, muxers)

    def test_the_error_text_is_never_taken_for_a_device(self):
        job, udid = self.wait([ERROR, ERROR, UDID])
        self.assertEqual(udid, UDID)

    def test_the_usb_service_is_restarted_once_and_the_user_told(self):
        muxers = FakeMuxers()
        job, udid = self.wait([ERROR, ERROR, ERROR, UDID], muxers)
        self.assertEqual((udid, muxers.restarts), (UDID, 1))
        self.assertEqual(sum("isn't answering" in line for line in job.lines), 1)

    def test_a_working_service_is_not_restarted(self):
        muxers = FakeMuxers()
        job, udid = self.wait(["", "", UDID], muxers)
        self.assertEqual((udid, muxers.restarts), (UDID, 0))

    def test_an_old_style_udid_is_found_too(self):
        udid = "a" * 40
        self.assertEqual(self.wait([udid + "\n"])[1], udid)

    def timeout(self, reply):
        with mock.patch.object(pairing, "_sh", return_value=(0, reply)), mock.patch.object(pairing.time, "sleep"), \
                mock.patch.object(pairing, "USB_TIMEOUT", -1):
            pairing._wait_for_usb(FakeJob())

    def test_a_timeout_with_no_device_says_so(self):
        with self.assertRaisesRegex(RuntimeError, "no device showed up"):
            self.timeout("")

    def test_a_timeout_with_a_silent_usb_service_says_that_instead(self):
        # the loop body must run once for the error to be seen, so allow a single pass
        times = iter([0, 0, 1000])
        with mock.patch.object(pairing, "_sh", return_value=(0, ERROR)), mock.patch.object(pairing.time, "sleep"), \
                mock.patch.object(pairing.time, "time", side_effect=lambda: next(times)):
            with self.assertRaisesRegex(RuntimeError, "isn't answering"):
                pairing._wait_for_usb(FakeJob())


class QuietHealth:
    def snapshot(self):
        return {"devices": [], "scanning": False, "anisette": True, "muxer": True}


class RenewEarly(Fresh):
    def setUp(self):
        super().setUp()
        self.api = App(Jobs(on_done=lambda: None), QuietHealth(), None)
        self.post = self.api.routes()["/api/settings"]

    def test_the_largest_choice_is_still_accepted(self):
        self.post({"renew_before_days": config.MAX_RENEW_BEFORE_DAYS})
        self.assertEqual(config.renew_before_days(), config.MAX_RENEW_BEFORE_DAYS)

    def test_a_choice_that_would_make_every_app_due_is_refused(self):
        for days in (config.MAX_RENEW_BEFORE_DAYS + 1, config.LIFETIME_DAYS, 0, -1):
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.post({"renew_before_days": days})
        self.assertEqual(config.renew_before_days(), 2)

    def test_a_value_already_saved_too_high_is_held_down(self):
        config.update({"RENEW_BEFORE_DAYS": 6})
        self.assertEqual(config.renew_before_days(), config.MAX_RENEW_BEFORE_DAYS)

    def test_the_state_tells_the_page_how_far_it_may_go(self):
        self.assertEqual(self.api.state()["config"]["max_renew_days"], config.MAX_RENEW_BEFORE_DAYS)


class WhyAway(Fresh):
    PHONE_MAC, PAD_MAC = "aa:bb:cc:00:00:01", "aa:bb:cc:00:00:02"

    def setUp(self):
        super().setUp()
        self.lockdown = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(devices, "LOCKDOWN_DIR", self.lockdown.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.lockdown.cleanup)

    def record(self, udid, mac):
        (Path(self.lockdown.name) / f"{udid}.plist").write_bytes(plistlib.dumps({"WiFiMACAddress": mac} if mac else {}))

    def announce(self, *macs):
        heard = [{"instance": f"{m}@fe80::1-supportsRP-24._apple-mobdev2._tcp.local", "txt": txt, "addrs": addrs}
                 for m, txt, addrs in ((m if isinstance(m, tuple) else (m, {}, [])) for m in macs)]
        return mock.patch.object(devices.mdns, "announcements", return_value=heard)

    def test_the_wifi_address_is_taken_from_the_name_a_device_announces_under(self):
        with self.announce(self.PHONE_MAC.upper()):
            (a,) = devices.wifi_announcements()
        self.assertEqual((a["mac"], a["instance"]), (self.PHONE_MAC, f"{self.PHONE_MAC.upper()}@fe80::1-supportsRP-24"))

    def test_it_reports_the_address_and_what_the_text_record_says(self):
        txt = {"identifier": "ID-9", "authTag": "a", "authTag#1": "b", "other": "x"}
        with self.announce((self.PAD_MAC, txt, ["fe80::1", "192.168.1.42"])):
            (a,) = devices.wifi_announcements()
        self.assertEqual((a["ip"], a["identifier"], a["auth_tags"]), ("192.168.1.42", "ID-9", 2))

    def test_one_address_can_be_asked_directly(self):
        with mock.patch.object(devices.mdns, "announcements", return_value=[]) as ask:
            devices.wifi_announcements(ip="192.168.1.42")
            devices.wifi_announcements()
        self.assertEqual([c.kwargs["dest"] for c in ask.call_args_list], [("192.168.1.42", 5353), None])

    def test_it_says_which_registered_device_is_announcing_and_which_is_silent(self):
        self.device(UDID, "iPhone")
        self.device("00008142-001105C62180C01C", "iPad")
        self.record(UDID, self.PHONE_MAC)
        self.record("00008142-001105C62180C01C", self.PAD_MAC)
        with self.announce(self.PHONE_MAC), mock.patch.object(devices, "usbmuxd_answers", return_value=True):
            report = devices.diagnose()
        self.assertTrue(report["usb_service"])
        self.assertEqual({d["name"]: d["announcing"] for d in report["devices"]}, {"iPhone": True, "iPad": False})
        self.assertEqual([a["mac"] for a in report["announcing"]], [self.PHONE_MAC])

    def test_a_pairing_record_without_a_wifi_address_is_reported_as_such(self):
        self.device(UDID, "iPad")
        self.record(UDID, None)
        with self.announce(self.PAD_MAC), mock.patch.object(devices, "usbmuxd_answers", return_value=True):
            (d,) = devices.diagnose()["devices"]
        self.assertEqual((d["pair_record_mac"], d["announcing"]), (None, False))

    def test_a_missing_or_broken_record_is_not_an_error(self):
        self.device(UDID, "iPad")
        self.assertIsNone(devices.pair_record_mac(UDID))
        (Path(self.lockdown.name) / f"{UDID}.plist").write_bytes(b"not a plist")
        self.assertIsNone(devices.pair_record_mac(UDID))

    def test_apple_tvs_are_left_out(self):
        self.tv()
        with self.announce(), mock.patch.object(devices, "usbmuxd_answers", return_value=True):
            self.assertEqual(devices.diagnose()["devices"], [])

    def test_the_page_can_ask_for_it(self):
        api = App(Jobs(on_done=lambda: None), QuietHealth(), None)
        with self.announce(), mock.patch.object(devices, "usbmuxd_answers", return_value=False):
            report = api.routes()["/api/devices/diagnose"]({})
        self.assertEqual((report["usb_service"], report["announcing"], report["devices"]), (False, [], []))

    def test_an_address_to_ask_must_be_an_ipv4_address(self):
        api = App(Jobs(on_done=lambda: None), QuietHealth(), None)
        with self.announce(), mock.patch.object(devices, "usbmuxd_answers", return_value=True):
            api.routes()["/api/devices/diagnose"]({"ip": "192.168.1.42"})
            for bad in ("not-an-ip", "1.2.3", "192.168.1.42; rm -rf /"):
                with self.subTest(ip=bad), self.assertRaises(ValueError):
                    api.routes()["/api/devices/diagnose"]({"ip": bad})
