"""IOS_SIGNER=plumesign: an iPhone or iPad is signed by plumesign (through the muxer) instead of AltServer."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from resigner import accounts, config, store

from .support import ROOT, UDID, Fresh
from .test_muxns import can_make_mount_namespaces

STUBS = ROOT / "tests" / "stubs"


class IosWithPlumesign(Fresh):
    def setUp(self):
        super().setUp()
        self.stub = Path(tempfile.mkdtemp(prefix="stub-"))
        (self.stub / "behaviour").mkdir()
        self.udid = self.device()
        self.a = accounts.save("a@example.com", "pw-a")
        accounts.verified_file(self.a, "appletv").touch()   # plumesign has signed this Apple ID in
        (self.stub / "sessions").write_text("a@example.com\n")
        self.log = Path(config.STATE) / "refresh.log"

    def calls(self):
        try:
            return [c.split("|") for c in (self.stub / "calls").read_text().splitlines()]
        except FileNotFoundError:
            return []

    def commands(self):
        try:
            return (self.stub / "sign_commands").read_text().split()
        except FileNotFoundError:
            return []

    def run_script(self, app, *flags, signer="plumesign", udid_listed=True, servers=None, muxns=False):
        env = {**os.environ, "PLUME_MUXNS": "1" if muxns else "0", "MUXNS_TARGET": str(self.stub / "run" / "usbmuxd"),
               "USBMUXD_SOCKET_ADDRESS": "127.0.0.1:1", "PATH": f"{STUBS}:{os.environ['PATH']}", "PYTHONPATH": str(ROOT),
               "DATA_DIR": config.DATA.as_posix(), "ALTSERVER_BIN": str(STUBS / "AltServer"),
               "STUB_DIR": str(self.stub), "STUB_UDID": UDID if udid_listed else "00000000-0000000000000000",
               "STUB_BUNDLE": "x", "STUB_PKI": "/nonexistent", "TV_LOCATE_TRIES": "1"}
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("IOS_SIGNER", None)
        if signer:
            env["IOS_SIGNER"] = signer
        if servers:
            env["ANISETTE_SERVER"] = servers
        cmd = ["bash", str(ROOT / "scripts" / "refresh.sh"), "--app", app, "--device", self.udid, *flags]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)

    def state(self, app):
        return Path(config.APPS) / app / "state" / self.udid

    def test_an_iphone_app_is_signed_with_plumesigns_sign_command_through_the_muxer(self):
        app = self.app("com.example.app", "App")
        r = self.run_script(app, "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.commands(), ["sign"])          # not sign-rsd, which is for an Apple TV
        (kind, email, ip, port, udid, server, xdg), = self.calls()
        self.assertEqual((email, ip, port, udid), ("a@example.com", "", "", UDID))   # no tunnel address for an iPhone
        self.assertEqual(xdg, str(Path(config.DATA) / "xdg"))
        self.assertEqual(accounts.pin_of(app, self.udid), self.a)
        self.assertGreater(store.read_state(self.state(app))["expiry"], time.time() + 6 * 86400)
        self.assertIn("OK refreshed", self.lines())
        self.assertNotIn("Apple TV", self.lines())

    @unittest.skipUnless(can_make_mount_namespaces(), "needs permission to make a mount namespace")
    def test_plumesign_runs_through_the_muxer_bridge_unless_it_is_switched_off(self):
        app = self.app("com.example.app", "App")
        r = self.run_script(app, "--force", muxns=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.commands(), ["sign"])
        self.assertIn("OK refreshed", self.lines())

    def lines(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_without_the_setting_an_iphone_still_goes_to_altserver(self):
        accounts.verified_file(self.a, "ios").touch()
        app = self.app("com.example.app", "App")
        self.run_script(app, "--force", signer=None)         # whether AltServer's install is verified isn't the point here
        self.assertEqual(self.commands(), [])                # plumesign was never called
        (email, *_), = self.calls()                          # the AltServer stub's record
        self.assertEqual(email, "a@example.com")

    def test_an_iphone_that_isnt_reachable_is_retried_later(self):
        app = self.app("com.example.app", "App")
        r = self.run_script(app, "--force", udid_listed=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertIn("not reachable", self.lines())
        self.assertEqual(store.read_state(self.state(app))["last_run"]["result"], "offline")

    def test_a_background_run_needs_an_apple_id_that_plumesign_has_signed_in(self):
        accounts.verified_file(self.a, "appletv").unlink()
        accounts.verified_file(self.a, "ios").touch()        # AltServer knows it, plumesign doesn't
        app = self.app("com.example.app", "App")
        r = self.run_script(app, "--force")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls(), [])
        self.assertIn("no Apple ID can sign", self.lines())

    def test_a_successful_install_marks_the_apple_id_as_signed_in_for_plumesign(self):
        accounts.verified_file(self.a, "appletv").unlink()
        app = self.app("com.example.app", "App")
        old = os.environ.get("IOS_SIGNER")
        os.environ["IOS_SIGNER"] = "plumesign"
        try:
            accounts.record(app, self.udid, self.a)
        finally:
            os.environ.pop("IOS_SIGNER", None) if old is None else os.environ.update(IOS_SIGNER=old)
        self.assertTrue(accounts.verified_file(self.a, "appletv").exists())
        self.assertFalse(accounts.verified_file(self.a, "ios").exists())

    def test_a_failing_anisette_server_is_set_aside_and_the_next_one_used(self):
        (self.stub / "badservers").write_text("https://bad.example\n")
        app = self.app("com.example.app", "App")
        r = self.run_script(app, "--force", servers="https://bad.example,https://good.example")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c[5] for c in self.calls()], ["https://bad.example", "https://good.example"])

    def test_a_recheck_still_reads_the_profiles_on_the_device(self):
        app = self.app("com.example.app", "App")
        r = self.run_script(app, "--recheck")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.commands(), [])
        self.assertNotIn("can't be checked from here", r.stdout + self.lines())


if __name__ == "__main__":
    unittest.main()
