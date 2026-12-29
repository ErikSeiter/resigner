import base64
import binascii
import hashlib
import hmac
import os
import plistlib
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import anisette, appletv, config, lockdown, mdns, store
from .config import ANISETTE, LOCKDOWN_DIR, USB_MUX
from .log import log

SCAN_POLL = 10              # seconds between two looks at the CHECK_MINUTES setting while waiting for the next scan
USB_DOWN_RESTART = 90      # seconds the USB service may stay silent before it is restarted
USB_RESTART_COOLDOWN = 600  # and the least time between two such restarts


class Muxers:
    NAMES = ("usbmuxd", "netmuxd")
    CMDS = {
        "usbmuxd": ["usbmuxd", "-f"],
        "netmuxd": ["netmuxd", "--host", "127.0.0.1", "-p", "27015", "--disable-unix",
                    "--upstream-usbmuxd", USB_MUX, "--plist-storage", LOCKDOWN_DIR],
    }

    def __init__(self):
        self.procs = {}
        self.lock = threading.Lock()

    def start(self):
        Path(LOCKDOWN_DIR).mkdir(parents=True, exist_ok=True)
        for name in self.NAMES:
            self._spawn(name)
            time.sleep(1)
        threading.Thread(target=self._supervise, daemon=True).start()

    def _spawn(self, name):
        with self.lock:
            log("starting", name)
            self.procs[name] = subprocess.Popen(self.CMDS[name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def restart_usb(self):
        """usbmuxd, then netmuxd, which sits in front of it."""
        self.restart("usbmuxd")
        time.sleep(2)
        self.restart("netmuxd")

    def restart(self, name):
        with self.lock:
            p = self.procs.get(name)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        self._spawn(name)

    def _supervise(self):
        while True:
            time.sleep(5)
            for name in self.NAMES:
                with self.lock:
                    dead = self.procs[name].poll() is not None
                if dead:
                    log(name, "exited, restarting")
                    time.sleep(2)
                    self._spawn(name)


def run_group(argv, timeout):
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        return p.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        log(f"{argv[0]}: killed after {timeout}s")
        return ""


def usbmuxd_answers():
    """False when the USB service doesn't answer. libimobiledevice then prints 'ERROR: Unable to retrieve device list!'
    instead of a device list, and no device on the cable can be seen until usbmuxd is restarted."""
    env = {k: v for k, v in os.environ.items() if k != "USBMUXD_SOCKET_ADDRESS"}  # the real socket, not netmuxd
    try:
        r = subprocess.run(["idevice_id", "-l"], env=env, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and "ERROR" not in r.stdout + r.stderr


WIFI_SERVICE = "_apple-mobdev2._tcp"


def wifi_announcements(timeout=4.0, ip=None):
    """The iPhones and iPads that announce themselves on this network for Wi-Fi connections, by the Wi-Fi address that
    is the start of the name they announce under, with the address they can be reached on and how their text record
    identifies them (newer iOS adds an identifier and authentication tags that netmuxd checks against the pairing).
    Only a device that is awake and has Wi-Fi connections switched on does that. With `ip`, that one address is asked
    directly instead of the whole network, which shows whether a device answers when the network passes no multicast."""
    out = []
    for a in mdns.announcements([WIFI_SERVICE], timeout, dest=(ip, mdns.MDNS_ADDR[1]) if ip else None):
        label = a["instance"].split("._apple-mobdev2")[0]
        tags = [v for k, v in a["txt"].items() if k.startswith("authTag")]
        out.append({"mac": label.split("@")[0].lower(), "instance": label,
                    "ip": next((x for x in a["addrs"] if ":" not in x), None),
                    "identifier": a["txt"].get("identifier"), "auth_tags": len(tags), "tags": tags})
    return out


def auth_tag(host_id, identifier):
    """What a device with Wi-Fi connections announces as proof that it was paired with this host (iOS 26.4 and later):
    8 bytes of HMAC-SHA256 over its identifier, keyed with HKDF-SHA512 of the HostID in the pairing record. This is the
    check netmuxd makes, the HKDF written out (no salt, no info, 32 bytes)."""
    prk = hmac.new(b"\0" * hashlib.sha512().digest_size, host_id.encode(), hashlib.sha512).digest()
    key = hmac.new(prk, b"\x01", hashlib.sha512).digest()[:32]
    return hmac.new(key, identifier.encode(), hashlib.sha256).digest()[:8]


def announces_with(record, announcement):
    """Does this announcement carry a tag that belongs to the pairing record?"""
    host_id, identifier = (record or {}).get("HostID"), announcement.get("identifier")
    if not (host_id and identifier):
        return False
    want = auth_tag(str(host_id), identifier)
    for tag in announcement.get("tags", []):
        try:
            if base64.b64decode(tag.strip(), validate=True) == want:
                return True
        except (binascii.Error, ValueError):
            pass
    return False


def pair_record(udid):
    """The pairing record netmuxd and usbmuxd keep for a device, or None when there is none that can be read."""
    try:
        with open(os.path.join(LOCKDOWN_DIR, f"{udid}.plist"), "rb") as f:
            record = plistlib.load(f)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def pair_record_mac(udid):
    """The Wi-Fi address kept in the pairing record of a device, or None when there is no record or no address."""
    return str((pair_record(udid) or {}).get("WiFiMACAddress") or "").lower() or None


def lockdown_probe(ip, timeout=3.0):
    """Does the device at this address take Wi-Fi connections? Its lockdown service listens on a port of its own, and
    only answers on Wi-Fi while the device is willing to be reached that way. No pairing is needed to ask what it is."""
    try:
        with socket.create_connection((ip, lockdown.LOCKDOWN_PORT), timeout=timeout) as s:
            s.settimeout(timeout)
            body = plistlib.dumps({"Request": "QueryType", "Label": "resigner"})
            s.sendall(struct.pack(">I", len(body)) + body)
            reply = plistlib.loads(lockdown._recv_exact(s, struct.unpack(">I", lockdown._recv_exact(s, 4))[0]))
    except ConnectionRefusedError:  # the device is there and says nothing listens: its own setting
        return {"port_open": False, "answers": None, "why": "refused"}
    except socket.timeout:          # nothing came back at all: the device is asleep, or something on the way drops it
        return {"port_open": False, "answers": None, "why": "timed out"}
    except (OSError, ValueError, struct.error) as e:
        return {"port_open": False, "answers": None, "why": f"no answer ({type(e).__name__})"}
    return {"port_open": True, "answers": reply.get("Type") if isinstance(reply, dict) else None}


def _plain(value):
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return value if isinstance(value, (str, int, float, bool)) or value is None else str(value)


def wireless_settings(udid):
    """What a device says about Wi-Fi connections, asked over whichever muxer can see it right now: its
    com.apple.mobile.wireless_lockdown settings, and its Wi-Fi address and iOS version. Or why it couldn't be asked."""
    problems = []
    for mux in (USB_MUX, os.environ.get("USBMUXD_SOCKET_ADDRESS", "127.0.0.1:27015")):
        try:
            ld = lockdown.Lockdown(udid, mux)
        except Exception as e:  # not on this muxer, no record, refused...
            problems.append(f"{mux}: {e}")
            continue
        try:
            return {"via": "usb" if mux == USB_MUX else "wifi", "wireless_lockdown": _plain(ld.get_all(lockdown.WIFI_DOMAIN)),
                    "wifi_address": ld.get(None, "WiFiAddress"), "ios": ld.get(None, "ProductVersion")}
        except Exception as e:
            problems.append(f"{mux}: {e}")
        finally:
            ld.close()
    return {"unavailable": problems}


def diagnose(ip=None):
    """Why a device might show as away: is the USB service answering, who announces itself on the Wi-Fi, and does the
    announcement of each registered device match the Wi-Fi address in its pairing record."""
    heard = wifi_announcements(ip=ip)
    devices = []
    for udid in store.device_ids():
        if store.device_kind(udid) != "ios":
            continue
        record = pair_record(udid)
        mac = pair_record_mac(udid)
        by_tag = [h["identifier"] for h in heard if announces_with(record, h)]
        by_mac = [h["identifier"] for h in heard if mac and h["mac"] == mac]
        devices.append({"udid": udid, "name": store.device_name(udid), "has_pair_record": record is not None,
                        "has_host_id": bool((record or {}).get("HostID")), "pair_record_mac": mac,
                        "announcing": bool(by_tag or by_mac), "matched_by_tag": by_tag, "matched_by_mac": by_mac,
                        "on_device": wireless_settings(udid)})
    for h in heard:  # the tags are only needed for the matching above
        h.pop("tags", None)
    report = {"usb_service": usbmuxd_answers(), "announcing": heard, "devices": devices}
    if ip:
        report["lockdown_service"] = lockdown_probe(ip)
    return report


def _mux_reachable():
    host, port = os.environ.get("USBMUXD_SOCKET_ADDRESS", "127.0.0.1:27015").rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), timeout=2).close()
        return True
    except OSError:
        return False


def _anisette_up():
    """True when at least one of the configured anisette servers answers."""
    for url in anisette.servers(ANISETTE):
        try:
            urllib.request.urlopen(url, timeout=3).read(64)
            return True
        except urllib.error.HTTPError:
            return True  # the server answered, just not with 200 (public servers often 404 on /)
        except Exception:
            continue
    return False


def _probe():
    devices = []
    for line in run_group(["probe.sh"], 60).splitlines():
        p = line.split("\t")
        if len(p) == 6:
            devices.append({"udid": p[0], "conn": p[1], "reachable": p[2] == "yes", "kind": "ios",
                            "name": p[3], "model": p[4], "ios": p[5]})
    return devices


class Health:
    def __init__(self):
        self.lock = threading.Lock()
        self.devices = []
        self.here = set()
        self.anisette = False
        self.muxer = False
        self.scanning = False
        self.on_arrival = lambda udid: None
        self.muxers = None            # set when Resigner runs the muxers itself
        self.usb_down_since = None
        self.last_usb_restart = 0

    def check_usb(self):
        """Restart a USB service that has stopped answering, so a device on the cable is seen again."""
        if not self.muxers:
            return
        now = time.time()
        if usbmuxd_answers():
            self.usb_down_since = None
            return
        if self.usb_down_since is None:
            self.usb_down_since = now
        if now - self.usb_down_since >= USB_DOWN_RESTART and now - self.last_usb_restart >= USB_RESTART_COOLDOWN:
            log("the USB service isn't answering, restarting it")
            self.last_usb_restart, self.usb_down_since = now, None
            self.muxers.restart_usb()

    def scan(self):
        with self.lock:
            if self.scanning:
                return
            self.scanning = True
        try:
            self.check_usb()
            muxer, anisette = _mux_reachable(), _anisette_up()
            devices = _probe() if muxer else []
            try:
                devices += appletv.scan_live()  # Apple TVs aren't behind the muxer; they are found by Bonjour
            except Exception as e:
                log("Apple TV scan failed:", e)
            known = {u.lower(): u for u in store.device_ids()}
            here = {known[d["udid"].lower()] for d in devices if d["reachable"] and d["udid"].lower() in known}
            with self.lock:
                arrived = here - self.here
                self.devices, self.here, self.anisette, self.muxer = devices, here, anisette, muxer
            for udid in sorted(arrived):
                self.on_arrival(udid)
        finally:
            with self.lock:
                self.scanning = False

    def scan_async(self):
        threading.Thread(target=self.scan, daemon=True).start()

    def loop(self):
        while True:
            self.scan()
            started = time.time()
            # the interval is the CHECK_MINUTES setting; it is read while waiting so that a change applies at once
            while time.time() - started < config.check_minutes() * 60:
                time.sleep(SCAN_POLL)

    def visible(self, udid):
        with self.lock:
            return next((d for d in self.devices if d["udid"] == udid), None)

    def snapshot(self):
        with self.lock:
            return {"devices": list(self.devices), "anisette": self.anisette,
                    "muxer": self.muxer, "scanning": self.scanning}
