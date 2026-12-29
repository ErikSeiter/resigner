"""resigner.muxns: a command that only knows usbmuxd's default socket path reaches netmuxd (TCP) instead."""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from resigner import muxns

from .support import ROOT


def can_make_mount_namespaces():
    try:
        return subprocess.run(["unshare", "-m", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class EchoServer:
    """Stands in for netmuxd: answers every line with 'netmuxd: <line>'."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.talk, args=(c,), daemon=True).start()

    def talk(self, c):
        with c, c.makefile("rwb") as f:
            for line in f:
                f.write(b"netmuxd: " + line)
                f.flush()

    def close(self):
        self.sock.close()


ASK = ("import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); "
       "s.sendall(b'hello\\n'); print(s.makefile('rb').readline().decode().strip())")


class Bridge(unittest.TestCase):
    def setUp(self):
        self.server = EchoServer()
        self.addCleanup(self.server.close)
        self.tmp = Path(tempfile.mkdtemp())

    def test_the_bridge_forwards_a_unix_socket_to_tcp(self):
        path = str(self.tmp / "mux.sock")
        listener = muxns.start_bridge(path, f"127.0.0.1:{self.server.port}")
        self.addCleanup(listener.close)
        r = subprocess.run([sys.executable, "-c", ASK, path], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.stdout.strip(), "netmuxd: hello", r.stderr)

    @unittest.skipUnless(can_make_mount_namespaces(), "needs permission to make a mount namespace")
    def test_a_command_finds_netmuxd_at_the_default_socket_path(self):
        target = str(self.tmp / "var" / "run" / "usbmuxd")   # a stand-in for /var/run/usbmuxd
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        r = subprocess.run([sys.executable, "-m", "resigner.muxns", "--tcp", f"127.0.0.1:{self.server.port}",
                            "--target", target, "--", sys.executable, "-c", ASK, target],
                           capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "netmuxd: hello")
        self.assertFalse(Path(target).exists())               # outside the command nothing was left behind

    @unittest.skipUnless(can_make_mount_namespaces(), "needs permission to make a mount namespace")
    def test_the_exit_status_of_the_command_is_passed_on(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        r = subprocess.run([sys.executable, "-m", "resigner.muxns", "--tcp", f"127.0.0.1:{self.server.port}",
                            "--target", str(self.tmp / "m"), "--", sys.executable, "-c", "raise SystemExit(7)"],
                           capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(r.returncode, 7, r.stderr)

    def test_without_a_command_it_says_how_to_use_it(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        r = subprocess.run([sys.executable, "-m", "resigner.muxns"], capture_output=True, text=True, timeout=20, env=env)
        self.assertEqual(r.returncode, 64)


if __name__ == "__main__":
    unittest.main()
