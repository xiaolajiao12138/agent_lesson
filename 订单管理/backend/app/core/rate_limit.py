import math
from collections import deque
from collections.abc import Callable
from threading import Lock
from time import monotonic


class SlidingwindowLimiter:
    def __init__(
        self, limit: int, window_seconds: float, clock: Callable[[], float] = monotonic
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._buckets: dict[str, deque[float]] = {}
        self._lock = Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            records = self._buckets.get(key)
            if records is None:
                records = deque()
                self._buckets[key] = records
            while records and records[0] <= cutoff:
                records.popleft()
            if len(records) >= self.limit:
                retry_after = max(1, math.ceil(records[0] + self.window_seconds - now))
                return False, retry_after
            records.append(now)
            return True, 0
