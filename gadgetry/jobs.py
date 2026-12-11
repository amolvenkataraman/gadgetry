"""Background jobs for the desktop app: one thread per job, a bounded log, a condition variable so the event stream
blocks instead of polling. Jobs that change a phone hold that phone's lock, so two never interleave."""
from __future__ import annotations

import collections
import secrets
import subprocess
import threading
import time
import traceback

from .common import Ctx, now_iso

MAX_LINES = 5000
MAX_JOBS = 60


class Job:
    def __init__(self, title: str, kind: str, serial: str | None, dry_run: bool):
        self.id = secrets.token_hex(5)
        self.title, self.kind, self.serial, self.dry_run = title, kind, serial, dry_run
        self.state = "queued"
        self.created, self.ended = now_iso(), None
        self.lines: collections.deque = collections.deque(maxlen=MAX_LINES)
        self.seq = 0
        self.result = None
        self.error = None
        self.cancel = threading.Event()
        self.cond = threading.Condition()
        self.procs: list[subprocess.Popen] = []

    def log(self, msg: str):
        with self.cond:
            for line in str(msg).splitlines() or [""]:
                self.seq += 1
                self.lines.append((self.seq, line))
            self.cond.notify_all()

    def finish(self, state: str):
        with self.cond:
            self.state = state
            self.ended = now_iso()
            self.cond.notify_all()

    @property
    def done(self) -> bool:
        return self.state in ("done", "failed", "cancelled")

    def wait_lines(self, after: int, timeout: float = 20.0) -> tuple[list, bool]:
        """Lines with seq > after; blocks up to timeout for new ones. Returns (lines, finished)."""
        with self.cond:
            if self.seq <= after and not self.done:
                self.cond.wait(timeout)
            return [ln for ln in self.lines if ln[0] > after], self.done

    def stop(self):
        self.cancel.set()
        for p in list(self.procs):
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        self.log("stop requested")

    def summary(self, with_lines: int = 0) -> dict:
        d = {"id": self.id, "title": self.title, "kind": self.kind, "serial": self.serial, "state": self.state,
             "dry_run": self.dry_run, "created": self.created, "ended": self.ended, "seq": self.seq,
             "result": self.result, "error": self.error}
        if with_lines:
            d["lines"] = list(self.lines)[-with_lines:]
        return d


class JobManager:
    def __init__(self):
        self.jobs: "collections.OrderedDict[str, Job]" = collections.OrderedDict()
        self._dev_locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    def _dev_lock(self, serial: str) -> threading.Lock:
        with self._lock:
            return self._dev_locks.setdefault(serial, threading.Lock())

    def start(self, title: str, fn, *, kind: str = "task", serial: str | None = None, dry_run: bool = False,
              exclusive: bool = True) -> Job:
        """fn(ctx) runs in a thread; its return value becomes job.result."""
        job = Job(title, kind, serial, dry_run)
        with self._lock:
            self.jobs[job.id] = job
            # forget the oldest finished jobs; one long-running job (logcat) must not stop the trimming
            for jid in [j.id for j in self.jobs.values() if j.done][:max(0, len(self.jobs) - MAX_JOBS)]:
                del self.jobs[jid]
        ctx = Ctx(log=job.log, dry_run=dry_run, cancel=job.cancel, job=job)

        def body():
            lock = self._dev_lock(serial) if (serial and exclusive and not dry_run) else None
            if lock and not lock.acquire(blocking=False):
                job.log("waiting for another job on this phone to finish...")
                lock.acquire()
            try:
                if job.cancel.is_set():                              # stopped while it waited: never start it
                    job.log("cancelled before it started")
                    job.finish("cancelled")
                    return
                job.state = "running"
                job.log(f"{'[DRY RUN] ' if dry_run else ''}{title}")
                t0 = time.time()
                job.result = fn(ctx)
                job.log(f"finished in {time.time() - t0:.1f}s")
                job.finish("cancelled" if job.cancel.is_set() else "done")
            except Exception as e:                                   # report, never kill the app
                job.error = str(e)
                job.log("ERROR: " + str(e))
                job.log(traceback.format_exc(limit=3))
                job.finish("failed")
            finally:
                if lock:
                    lock.release()

        threading.Thread(target=body, name=f"job-{job.id}", daemon=True).start()
        return job

    def get(self, jid: str) -> Job | None:
        with self._lock:
            return self.jobs.get(jid)

    def _all(self) -> list[Job]:
        """A copy: start() may add/trim jobs from another thread while the caller iterates."""
        with self._lock:
            return list(self.jobs.values())

    def list(self) -> list[dict]:
        return [j.summary() for j in reversed(self._all())]

    def stop_all(self):
        for j in self._all():
            if not j.done:
                j.stop()
