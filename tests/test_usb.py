import base64
import plistlib
import socket
import struct
import subprocess
import threading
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
        for patcher in (mock.patch.object(devices, "LOCKDOWN_DIR", self.lockdown.name),
                        mock.patch.object(devices, "wireless_settings", return_value={"unavailable": []})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.lockdown.cleanup)

    def record(self, udid, mac, host_id=None):
        info = {**({"WiFiMACAddress": mac} if mac else {}), **({"HostID": host_id} if host_id else {})}
        (Path(self.lockdown.name) / f"{udid}.plist").write_bytes(plistlib.dumps(info))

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

    def tag(self, host_id, identifier):
        return base64.b64encode(devices.auth_tag(host_id, identifier)).decode()

    def test_the_tag_is_what_hkdf_sha512_and_hmac_sha256_give(self):
        """Checked against an independent HKDF-SHA512 (RFC 5869, no salt, no info) written out step by step."""
        import hashlib, hmac
        host_id, ident = "5D4D1B52-2C57-4E69-9A38-0C5E0F8A6E11", "4F96E9F0-2838-4FD6-8648-0F8F06C8371B"
        extract = hmac.new(bytes(64), host_id.encode(), hashlib.sha512).digest()
        okm = hmac.new(extract, b"\x01", hashlib.sha512).digest()[:32]
        self.assertEqual(devices.auth_tag(host_id, ident), hmac.new(okm, ident.encode(), hashlib.sha256).digest()[:8])
        self.assertEqual(len(devices.auth_tag(host_id, ident)), 8)
        self.assertNotEqual(devices.auth_tag(host_id, ident), devices.auth_tag(host_id, ident.lower()))

    def test_a_device_is_matched_by_the_tag_it_announces_even_when_the_wifi_address_differs(self):
        self.device(UDID, "iPhone")
        self.record(UDID, "68:44:65:d1:21:9c", host_id="HOST-1")  # the hardware address, not the private one in use
        mine = (self.PHONE_MAC, {"identifier": "ID-1", "authTag": "AAAAAAAAAAA=", "authTag#1": self.tag("HOST-1", "ID-1")}, [])
        other = (self.PAD_MAC, {"identifier": "ID-2", "authTag": self.tag("HOST-9", "ID-2")}, [])
        with self.announce(mine, other), mock.patch.object(devices, "usbmuxd_answers", return_value=True):
            report = devices.diagnose()
        (d,) = report["devices"]
        self.assertEqual((d["announcing"], d["matched_by_tag"], d["matched_by_mac"]), (True, ["ID-1"], []))
        self.assertNotIn("tags", report["announcing"][0])

    def test_a_tag_made_for_another_pairing_does_not_match(self):
        self.device(UDID, "iPad")
        self.record(UDID, "68:44:65:d1:21:9c", host_id="HOST-1")
        heard = (self.PAD_MAC, {"identifier": "ID-2", "authTag": self.tag("HOST-OLD", "ID-2")}, [])
        with self.announce(heard), mock.patch.object(devices, "usbmuxd_answers", return_value=True):
            (d,) = devices.diagnose()["devices"]
        self.assertEqual((d["announcing"], d["has_host_id"]), (False, True))

    def test_garbage_in_a_tag_or_a_record_without_a_host_id_never_matches_or_crashes(self):
        for rec in ({"HostID": "HOST-1"}, {}, None):
            for tag in ("not base64!!", "", "AAAA"):
                with self.subTest(rec=rec, tag=tag):
                    self.assertFalse(devices.announces_with(rec, {"identifier": "ID", "tags": [tag]}))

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


class LockdownOnWifi(Fresh):
    def serve(self, answer=b""):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)

        def run():
            conn, _ = server.accept()
            with conn:
                size = struct.unpack(">I", conn.recv(4))[0]
                conn.recv(size)
                if answer:
                    conn.sendall(struct.pack(">I", len(answer)) + answer)
        threading.Thread(target=run, daemon=True).start()
        return server.getsockname()[1]

    def probe(self, port):
        with mock.patch.object(devices.lockdown, "LOCKDOWN_PORT", port):
            return devices.lockdown_probe("127.0.0.1", timeout=2)

    def test_a_device_that_answers_is_reported_as_taking_wifi_connections(self):
        port = self.serve(plistlib.dumps({"Request": "QueryType", "Type": "com.apple.mobile.lockdown"}))
        self.assertEqual(self.probe(port), {"port_open": True, "answers": "com.apple.mobile.lockdown"})

    def test_a_closed_port_is_reported_as_closed(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertEqual(self.probe(port), {"port_open": False, "answers": None, "why": "refused"})

    def test_a_port_that_opens_and_hangs_up_without_an_answer_counts_as_not_answering(self):
        result = self.probe(self.serve(b""))
        self.assertFalse(result["port_open"])
        self.assertTrue(result["why"].startswith("no answer"))

    def test_a_silent_address_is_told_apart_from_a_refusing_one(self):
        with mock.patch.object(devices.socket, "create_connection", side_effect=socket.timeout):
            self.assertEqual(devices.lockdown_probe("192.168.1.204")["why"], "timed out")

    def test_it_is_part_of_the_report_only_when_an_address_was_given(self):
        with mock.patch.object(devices.mdns, "announcements", return_value=[]), \
                mock.patch.object(devices, "usbmuxd_answers", return_value=True), \
                mock.patch.object(devices, "lockdown_probe", return_value={"port_open": False, "answers": None, "why": "refused"}) as probe:
            self.assertNotIn("lockdown_service", devices.diagnose())
            self.assertEqual(devices.diagnose("192.168.1.204")["lockdown_service"]["why"], "refused")
        probe.assert_called_once_with("192.168.1.204")


class AskTheDevice(Fresh):
    class FakeLockdown:
        closed = False

        def __init__(self, udid, mux):
            self.mux = mux

        def get_all(self, domain=None):
            return {"EnableWifiConnections": True, "Blob": b"xyz", "Nested": {"when": 1}}

        def get(self, domain, key):
            return {"WiFiAddress": "44:09:da:76:49:18", "ProductVersion": "27.2"}[key]

        def close(self):
            AskTheDevice.FakeLockdown.closed = True

    def test_what_the_device_says_is_reported_without_raw_blobs(self):
        with mock.patch.object(devices.lockdown, "Lockdown", self.FakeLockdown):
            info = devices.wireless_settings(UDID)
        self.assertEqual(info["via"], "usb")
        self.assertEqual(info["wireless_lockdown"], {"EnableWifiConnections": True, "Blob": "<3 bytes>", "Nested": {"when": 1}})
        self.assertEqual((info["wifi_address"], info["ios"]), ("44:09:da:76:49:18", "27.2"))
        self.assertTrue(self.FakeLockdown.closed)

    def test_a_device_the_muxers_cant_see_says_why_for_each(self):
        def refuse(udid, mux):
            raise LookupError(f"device {udid} not visible to the muxer")
        with mock.patch.object(devices.lockdown, "Lockdown", refuse):
            info = devices.wireless_settings(UDID)
        self.assertEqual(len(info["unavailable"]), 2)
        self.assertIn("not visible", info["unavailable"][0])

    def test_the_wifi_muxer_is_tried_when_the_cable_one_has_nothing(self):
        def second_only(udid, mux):
            if mux == devices.USB_MUX:
                raise LookupError("no")
            return self.FakeLockdown(udid, mux)
        with mock.patch.object(devices.lockdown, "Lockdown", second_only):
            self.assertEqual(devices.wireless_settings(UDID)["via"], "wifi")


class EnableWifi(Fresh):
    class Device:
        """A device that keeps the keys of the Wi-Fi domain apart by case, like iOS does."""
        def __init__(self, accept=True):
            self.values, self.accept = {}, accept

        def __call__(self, udid, mux):
            return self

        def set(self, domain, key, value):
            if self.accept:
                self.values[(domain, key)] = value

        def get(self, domain, key):
            return self.values.get((domain, key))

        def get_all(self, domain):
            return {k: v for (d, k), v in self.values.items() if d == domain}

        def close(self):
            pass

    def test_the_key_is_spelled_the_way_the_device_spells_it(self):
        from resigner import lockdown
        self.assertEqual(lockdown.WIFI_KEY, "EnableWifiConnections")
        device = self.Device()
        with mock.patch.object(lockdown, "Lockdown", device):
            self.assertTrue(lockdown.enable_wifi(UDID, "/var/run/usbmuxd"))
        self.assertEqual(device.values, {(lockdown.WIFI_DOMAIN, "EnableWifiConnections"): True})

    def test_a_device_that_does_not_keep_the_setting_is_not_reported_as_switched_on(self):
        from resigner import lockdown
        with mock.patch.object(lockdown, "Lockdown", self.Device(accept=False)):
            self.assertFalse(lockdown.enable_wifi(UDID, "/var/run/usbmuxd"))
