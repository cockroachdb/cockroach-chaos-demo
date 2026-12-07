"""Stop Payments when nobody has been at the stage for a while (PAYMENTS_IDLE_STOP).

For an instance many people share. Whoever starts Payments there and walks away leaves a few hundred transactions a
second running on everybody's cluster, for days if nobody notices. Somebody is at the stage for as long as a page
holds its event stream open or anything asks the API; a laptop sets nothing and its presenter decides.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

log = logging.getLogger(__name__)


class IdleStop:
    def __init__(self, workload, events, *, minutes: int | None, clock: Callable[[], float] = time.monotonic,
                 interval: float = 30.0):
        self._workload = workload
        self._events = events
        self._minutes = minutes
        self._clock = clock  # monotonic: a wall clock that is stepped forward would read as a long absence
        self._interval = interval
        self._seen = clock()
        self._stop = threading.Event()

    def seen(self) -> None:
        """Somebody is at the stage: a page asked for the state, or a request came in."""
        self._seen = self._clock()

    def tick(self) -> bool:
        if self._minutes is None or not self._workload.running or self._clock() - self._seen < self._minutes * 60:
            return False
        self._workload.stop()
        self._events.publish(f"Payments stopped: nobody has had the stage open for {self._minutes} "
                             f"minute{'' if self._minutes == 1 else 's'}", "warn")
        return True

    def start(self) -> None:
        if self._minutes is None:
            return

        def loop():
            while not self._stop.wait(self._interval):
                try:
                    self.tick()
                except Exception:
                    log.exception("idle stop failed")
        threading.Thread(target=loop, daemon=True, name="idle-stop").start()
