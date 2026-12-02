"""Frost scores for targets, one parcel job at a time.

Targets go through the same parcel-job queue as Hermes's listings (backend/jobs.py), so they
get the same frost model and the same scale. They never crowd it: a target job is submitted
only when nothing else is queued or running, and only one is ever in flight, so a listing
waits behind at most one target. A background loop collects finished jobs into the tracker.
"""
import logging
import threading

from .. import jobs
from .store import Store

log = logging.getLogger("vta.targets.frost")

INTERVAL_S = 60


class FrostTrickle:
    def __init__(self, store: Store, parcel_jobs, model_version, interval_s=INTERVAL_S):
        self.store = store
        self.jobs = parcel_jobs
        self.model_version = model_version
        self.interval = interval_s
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------ one tick
    def collect(self):
        """Record finished target jobs. Returns how many are still in flight."""
        waiting = 0
        for row in self.store.frost_in_flight():
            st = self.jobs.read_status(row["job_id"])
            if st is None:
                self.store.frost_result(row["pid"], "failed", error="the parcel job is gone")
            elif st.get("status") == "done":
                self.store.frost_result(row["pid"], "done", metrics=st.get("metrics"))
            elif st.get("status") == "failed":
                self.store.frost_result(row["pid"], "failed", error=st.get("error"))
            elif st.get("status") == "needs_confirmation":
                reasons = (st.get("parcel") or {}).get("reasons") or []
                self.store.frost_result(row["pid"], "needs_confirmation",
                                        error="; ".join(reasons) or "needs confirmation")
            else:
                waiting += 1
        return waiting

    def submit(self):
        """Submit the next target if the queue is idle. Returns the PID submitted, or None."""
        if not self.jobs.idle():
            return None
        pid = self.store.frost_next(self.model_version)
        if pid is None:
            return None
        try:
            job_id = self.jobs.submit({"pid": pid, "ref": f"target:{pid}"})
        except jobs.QueueFull:
            return None
        self.store.frost_submitted(pid, job_id)
        log.info("target %s submitted for a frost score (job %s)", pid, job_id)
        return pid

    def tick(self):
        if self.collect() == 0:
            return self.submit()
        return None

    # --------------------------------------------------------------- the loop
    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:                       # never let the loop die
                log.exception("frost trickle tick failed")
            self._stop.wait(self.interval)

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="targets-frost",
                                            daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
