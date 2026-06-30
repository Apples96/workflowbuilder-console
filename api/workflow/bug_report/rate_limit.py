"""Per-key rate limiter (sliding-window). Pure in-memory, single-process.

Good enough for the bug-reporter use case — one report-per-key-per-window-ish
matters for spam, not for hard correctness. If we ever go multi-replica we'd
swap this for the existing Upstash Redis dep."""

import time
from collections import defaultdict, deque
from typing import Deque, Dict


class RateLimited(Exception):
    """Raised when a key exceeds its quota. Carries seconds until reset."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"Rate limit hit; retry in {retry_after_seconds}s")
        self.retry_after_seconds = retry_after_seconds


class RateLimiter:
    """Sliding-window counter keyed on an opaque string."""

    def __init__(self, max_calls: int, window_seconds: int) -> None:
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        """Record a call; raise RateLimited if over quota."""
        now = time.monotonic()
        bucket = self._buckets[key]
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_calls:
            retry_after = int(self.window_seconds - (now - bucket[0])) + 1
            raise RateLimited(retry_after_seconds=max(1, retry_after))
        bucket.append(now)
