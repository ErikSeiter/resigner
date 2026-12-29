import os
import shlex
import subprocess
import threading
import time
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG = DATA / "config.env"
STATE = DATA / "state"
APPS = DATA / "apps"
DEVICES = DATA / "devices"
GROUPS = DATA / "groups"
ACCOUNTS = DATA / "accounts"
UI_FILE = DATA / "ui.json"
PENDING_IPA = DATA / ".pending.ipa"

MUX = os.environ.get("MUX", "builtin")
PORT = int(os.environ.get("UI_PORT", "8080"))
ANISETTE = os.environ.get("ANISETTE_SERVER", "https://new.ani.sidestore.io")
USB_MUX = "/var/run/usbmuxd"
LOCKDOWN_DIR = "/var/lib/lockdown"
LIFETIME_DAYS = 7
# A signature is 'due' once its whole days left are <= the threshold. A freshly signed app has LIFETIME_DAYS - 1 whole days
# left, so anything above LIFETIME_DAYS - 2 would make every app due again right after it was signed.
MAX_RENEW_BEFORE_DAYS = LIFETIME_DAYS - 2

# RENEW_BEFORE_DAYS: an app is re-signed once fewer than RENEW_BEFORE_DAYS + 1 days are left on its signature, so a
#   value of 5 re-signs it every day (a new signature lasts 7 days) and 2 about every 4 days.
# CHECK_MINUTES: how often the devices are looked at (and how soon a device that comes online is noticed).
# RESIGN_TOGETHER: when one app on a device is due, every app on that device is re-signed in the same visit.
KEYS = ["APPLE_ID", "APPLE_PASSWORD", "RENEW_BEFORE_DAYS", "AUTO_CHECK", "CHECK_MINUTES", "RESIGN_TOGETHER"]
DEFAULTS = {"RENEW_BEFORE_DAYS": "2", "AUTO_CHECK": "1", "CHECK_MINUTES": "5", "RESIGN_TOGETHER": "1"}
MIN_CHECK_MINUTES, MAX_CHECK_MINUTES = 1, 60

if MUX == "builtin":
    os.environ["USBMUXD_SOCKET_ADDRESS"] = "127.0.0.1:27015"
os.environ["DATA_DIR"] = str(DATA)
os.environ["ANISETTE_SERVER"] = ANISETTE

_lock = threading.Lock()


def read_env(path, keys, defaults=None):
    out = {k: (defaults or {}).get(k, "") for k in keys}
    if path.exists():
        script = 'set -a; . "$1"; shift; for k; do printf "%s\\0%s\\0" "$k" "${!k-}"; done'
        r = subprocess.run(["bash", "-c", script, "_", str(path), *keys], capture_output=True)
        parts = r.stdout.split(b"\0")
        for k, v in zip(parts[0::2], parts[1::2]):
            if v:
                out[k.decode()] = v.decode("utf-8", "replace")
    return out


def write_env(path, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.writelines(f"{k}={shlex.quote(str(v))}\n" for k, v in values.items())
    os.replace(tmp, path)


def read():
    return read_env(CONFIG, KEYS, DEFAULTS)


def update(values):
    with _lock:
        cfg = read()
        cfg.update({k: str(v) for k, v in values.items() if k in KEYS})
        write_env(CONFIG, cfg)
        return cfg


def renew_before_days(cfg=None):
    return max(1, min(int((cfg or read())["RENEW_BEFORE_DAYS"] or 2), MAX_RENEW_BEFORE_DAYS))


def check_minutes(cfg=None):
    try:
        minutes = int((cfg or read())["CHECK_MINUTES"] or DEFAULTS["CHECK_MINUTES"])
    except ValueError:
        minutes = int(DEFAULTS["CHECK_MINUTES"])
    return max(MIN_CHECK_MINUTES, min(minutes, MAX_CHECK_MINUTES))


def resign_together(cfg=None):
    return (cfg or read())["RESIGN_TOGETHER"] != "0"


def due_window(cfg=None):
    """Seconds: an app whose signature has less than this left is due (the same rule as scripts/refresh.sh, which
    counts whole days: it re-signs at 'days left <= RENEW_BEFORE_DAYS')."""
    return (renew_before_days(cfg) + 1) * 86400


def is_due(expiry, now=None, cfg=None):
    return not expiry or expiry - (time.time() if now is None else now) < due_window(cfg)
