"""Runs a command that can only talk to the usbmuxd at its default socket path, so that it reaches netmuxd instead.

    python3 -m resigner.muxns [--tcp HOST:PORT] [--target PATH] -- COMMAND [ARGS...]

Why: plumesign's `sign` command looks the iPhone up through usbmuxd's default unix socket (/var/run/usbmuxd) and
ignores USBMUXD_SOCKET_ADDRESS there. In this container that socket belongs to the real usbmuxd, which only knows
devices on USB. The iPhones and iPads that are reached over Wi-Fi are known to netmuxd, which listens on TCP
127.0.0.1:27015. So the command is started in a private mount namespace in which the default socket path is
replaced by a socket that this process forwards to netmuxd. Nothing outside the command's namespace changes.
"""
import ctypes
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading

DEFAULT_TARGET = "/var/run/usbmuxd"
DEFAULT_TCP = "127.0.0.1:27015"

CLONE_NEWNS = 0x00020000
MS_BIND = 0x1000
MS_REC = 0x4000
MS_PRIVATE = 1 << 18


def _pump(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _serve(listener, host, port):
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        try:
            upstream = socket.create_connection((host, port), timeout=10)
            upstream.settimeout(None)
        except OSError:
            client.close()
            continue
        for a, b in ((client, upstream), (upstream, client)):
            threading.Thread(target=_pump, args=(a, b), daemon=True).start()


def start_bridge(path, tcp):
    """Listens on a unix socket at `path` and forwards every connection to the TCP address `tcp`."""
    host, port = tcp.rsplit(":", 1)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    os.chmod(path, 0o600)
    listener.listen(16)
    threading.Thread(target=_serve, args=(listener, host, int(port)), daemon=True).start()
    return listener


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def _check(rc, what):
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"{what}: {os.strerror(err)}")


def enter(source, target):
    """In a new mount namespace of this process, makes `target` an alias of the socket file `source`."""
    libc = _libc()
    _check(libc.unshare(CLONE_NEWNS), "unshare")
    _check(libc.mount(None, b"/", None, MS_REC | MS_PRIVATE, None), "make mounts private")
    if not os.path.exists(target):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        open(target, "a").close()
    _check(libc.mount(os.fsencode(source), os.fsencode(target), None, MS_BIND, None), f"bind {source} over {target}")


def _child(source, target, cmd):
    try:
        enter(source, target)
    except OSError as e:
        print(f"muxns: {e}", file=sys.stderr)
        sys.exit(70)
    os.execvp(cmd[0], cmd)


def run(cmd, tcp=DEFAULT_TCP, target=DEFAULT_TARGET):
    tmp = tempfile.mkdtemp(prefix="muxns-")
    path = os.path.join(tmp, "mux.sock")
    listener = start_bridge(path, tcp)
    proc = None
    existed = os.path.lexists(target)
    try:
        proc = subprocess.Popen([sys.executable, "-m", "resigner.muxns", "--child", path, target, "--", *cmd])
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda s, _f: proc.send_signal(s))
        return proc.wait()
    finally:
        listener.close()
        if not existed and os.path.isfile(target) and os.path.getsize(target) == 0:
            os.unlink(target)   # the mount point the child had to make
        for remove, p in ((os.unlink, path), (os.rmdir, tmp)):
            try:
                remove(p)
            except OSError:
                pass


def main(argv):
    if "--" not in argv:
        print(__doc__, file=sys.stderr)
        return 64
    head, cmd = argv[:argv.index("--")], argv[argv.index("--") + 1:]
    if not cmd:
        return 64
    if head and head[0] == "--child":
        _child(head[1], head[2], cmd)   # does not return
    opts = {head[i]: head[i + 1] for i in range(0, len(head) - 1, 2)}
    try:
        return run(cmd, opts.get("--tcp", os.environ.get("USBMUXD_SOCKET_ADDRESS", DEFAULT_TCP)),
                   opts.get("--target", os.environ.get("MUXNS_TARGET", DEFAULT_TARGET)))
    except OSError as e:
        print(f"muxns: {e}", file=sys.stderr)
        return 70


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
