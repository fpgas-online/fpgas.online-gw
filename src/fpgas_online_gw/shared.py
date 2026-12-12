"""One job at a time for each thing: callers that come while it runs get its result instead of starting another."""

import threading
from concurrent.futures import Future

from fpgas_online_gw.errors import BusyError


class Shared:
    def __init__(self, most):
        self._most = most  # jobs at once, over all keys
        self._running = {}  # {key: Future}
        self._lock = threading.Lock()

    def start(self, key, job):
        """The Future of the job that runs for `key`: the one already running, else `job` (a function), started now in a
        thread of its own. BusyError when that would be more than `most` jobs. Nothing is kept after a job ends."""
        with self._lock:
            if key in self._running:
                return self._running[key]
            if len(self._running) >= self._most:
                raise BusyError(f"{self._most} are running already; try again in a few seconds")
            future = Future()
            # a daemon: a job that hangs does not keep the service from stopping
            threading.Thread(target=self._run, args=(key, job, future), daemon=True).start()
            self._running[key] = future
            return future

    def _run(self, key, job, future):
        try:
            result, fault = job(), None
        except Exception as exc:
            result, fault = None, exc
        with self._lock:
            del self._running[key]
        if fault is None:
            future.set_result(result)
        else:
            future.set_exception(fault)
