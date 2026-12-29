import threading
import time

from . import accounts, config, store
from .config import APPS
from .jobs import run_capture
from .log import log

DUE_INTERVAL = 30 * 60
IDLE_INTERVAL = 6 * 60 * 60
ARRIVAL_DEBOUNCE = 5 * 60
RUN_TIMEOUT = 6 * 60 * 60


def configured(cfg=None):
    return bool(accounts.configured() and store.device_ids() and store.app_ids())


class Watcher:
    def __init__(self, jobs, health):
        self.jobs, self.health = jobs, health
        self.next_run = time.time() + 120
        self.last_poke = {}
        self.queue = set()
        self.lock = threading.Lock()

    def expiries(self):
        for app_id in store.app_ids():
            for udid in store.app_devices(app_id):
                yield store.read_state(APPS / app_id / "state" / udid)["expiry"]

    def due(self):
        cfg = config.read()
        return any(config.is_due(e, cfg=cfg) for e in self.expiries())

    def next_wait(self, now=None):
        """Seconds until the timer should look again: soon (a retry) when something is due already, otherwise when
        the first signature falls due, but never sooner than a check interval and never later than IDLE_INTERVAL."""
        now = time.time() if now is None else now
        cfg = config.read()
        window, check = config.due_window(cfg), config.check_minutes(cfg) * 60
        wait = IDLE_INTERVAL
        for e in self.expiries():
            if config.is_due(e, now, cfg):
                return max(DUE_INTERVAL, check)
            wait = min(wait, e - window - now + 1)
        return max(wait, check)

    def schedule(self):
        self.next_run = time.time() + self.next_wait()

    def poke(self, udid):
        now = time.time()
        with self.lock:
            if now - self.last_poke.get(udid, 0) < ARRIVAL_DEBOUNCE:
                return
            self.last_poke[udid] = now
            self.queue.add(udid)
        log(f"watcher: {store.device_name(udid)} came online")

    def loop(self):
        while True:
            time.sleep(5)
            timer = time.time() >= self.next_run
            with self.lock:
                queued = sorted(self.queue)
            if not timer and not queued:
                continue
            cfg = config.read()
            if cfg["AUTO_CHECK"] != "1" or not configured(cfg):
                with self.lock:
                    self.queue.clear()
                self.schedule()
                continue
            job = self.jobs.claim_auto()
            if not job:
                continue
            with self.lock:
                self.queue.clear()
            try:
                for udid in [None] if timer else queued:
                    run_capture(job, ["refresh.sh"] + (["--device", udid] if udid else []), RUN_TIMEOUT)
            finally:
                job.ended = time.time()
                if job.lines:
                    log("watcher:", job.lines[-1])
                self.schedule()
                self.health.scan()
