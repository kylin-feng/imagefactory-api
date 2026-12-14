"""Thread-safe in-process rate limiting.

This is intentionally small and dependency-free.  It protects a single process
only; deployments with several workers must put a shared limiter (Redis or the
database) in front.  Buckets are pruned lazily so the dictionary cannot grow
without bound.
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, Optional, Tuple


@dataclass(frozen=True)
class Reservation:
    key: str
    at: float
    window: float


class RateLimiter:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sweep_every: int = 256,
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: Dict[str, Tuple[float, Deque[float]]] = {}
        self._calls = 0
        self._sweep_every = max(1, sweep_every)

    def _prune(self, window: float, events: Deque[float], now: float) -> None:
        cutoff = now - window
        while events and events[0] <= cutoff:
            events.popleft()

    def _maybe_sweep(self, now: float) -> None:
        self._calls += 1
        if self._calls % self._sweep_every:
            return
        stale = [
            key
            for key, (window, events) in self._buckets.items()
            if not events or now - events[-1] >= window
        ]
        for key in stale:
            self._buckets.pop(key, None)

    def reserve(self, key: str, limit: int, window: float) -> Optional[Reservation]:
        """Record one event if the bucket is below ``limit``.

        Returns a reservation that can be released if the request is later
        rejected for another reason (for example insufficient credits).
        """
        if limit <= 0 or window <= 0:
            return None
        now = self._clock()
        with self._lock:
            self._maybe_sweep(now)
            bucket = self._buckets.get(key)
            if bucket is None:
                events: Deque[float] = deque()
            else:
                bucket_window, events = bucket
                if bucket_window != window:
                    self._prune(window, events, now)
            self._prune(window, events, now)
            if len(events) >= limit:
                self._buckets[key] = (window, events)
                return None
            events.append(now)
            self._buckets[key] = (window, events)
            return Reservation(key=key, at=now, window=window)

    def release(self, reservation: Optional[Reservation]) -> None:
        if reservation is None:
            return
        with self._lock:
            bucket = self._buckets.get(reservation.key)
            if not bucket:
                return
            window, events = bucket
            try:
                events.remove(reservation.at)
            except ValueError:
                return
            if not events:
                self._buckets.pop(reservation.key, None)
            else:
                self._buckets[reservation.key] = (window, events)

    def reset(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)

    def retry_after(self, key: str, window: float) -> int:
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if not bucket:
                return 0
            _, events = bucket
            self._prune(window, events, now)
            if not events:
                return 0
            return max(1, int(math.ceil(window - (now - events[0]))))

    def size(self) -> int:
        with self._lock:
            return len(self._buckets)
