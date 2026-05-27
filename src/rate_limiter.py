"""Token-bucket rate limiter for Gemini API calls + daily quota detection.

The free tier publishes a per-minute RPM cap and a per-day RPD cap. Backoff
handles transient 429s; this module proactively rate-limits BEFORE we hit
the per-minute cap, and surfaces a typed exception when the per-day cap is
exhausted so the pipeline can checkpoint and exit cleanly.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass


class QuotaExhausted(Exception):
    """Raised when Gemini reports the DAILY quota has been hit.

    The pipeline catches this, writes any in-progress rows to result.csv,
    and surfaces a 'resume tomorrow' message. The sqlite cache already
    persists successful responses so re-running picks up where we left off.
    """


_DAILY_QUOTA_MARKERS = (
    "per_day",
    "per day",
    "generate_requests_per_model_per_day",
    "requests_per_day",
    "RequestsPerDay".lower(),
)


def is_daily_quota_error(err: Exception) -> bool:
    """Inspect a Gemini error to distinguish daily quota from per-minute throttle.

    Daily quota = no point retrying today. Per-minute = exponential backoff.
    Gemini APIError stringifies its quota metric in the body.
    """
    text = str(err).lower()
    if "resource_exhausted" not in text and "429" not in text:
        return False
    return any(marker in text for marker in _DAILY_QUOTA_MARKERS)


@dataclass
class _BucketState:
    capacity: float
    tokens: float
    last_refill: float
    refill_per_sec: float


class TokenBucket:
    """Async token bucket. acquire() blocks until 1 token is available.

    Default 60 RPM = 1 token/sec, bucket capacity 5 (short bursts allowed).
    Combine with bounded concurrency: cap = min(max_concurrent, capacity).
    """

    def __init__(self, rpm: float = 60.0, burst: float = 5.0) -> None:
        if rpm <= 0:
            raise ValueError("rpm must be positive")
        self._state = _BucketState(
            capacity=float(burst),
            tokens=float(burst),
            last_refill=time.monotonic(),
            refill_per_sec=rpm / 60.0,
        )
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self._state.last_refill
                self._state.tokens = min(
                    self._state.capacity,
                    self._state.tokens + elapsed * self._state.refill_per_sec,
                )
                self._state.last_refill = now
                if self._state.tokens >= 1.0:
                    self._state.tokens -= 1.0
                    return
                deficit = 1.0 - self._state.tokens
                wait = deficit / self._state.refill_per_sec
            await asyncio.sleep(wait)

    def stats(self) -> dict[str, float]:
        return {
            "tokens": round(self._state.tokens, 2),
            "capacity": self._state.capacity,
            "rpm": round(self._state.refill_per_sec * 60.0, 1),
        }


# Sample a quota-error string for unit tests. Gemini formats errors like:
#  "429 RESOURCE_EXHAUSTED ... quota_metric: ...per_day ..."
SAMPLE_DAILY_QUOTA_ERROR = (
    "429 RESOURCE_EXHAUSTED: Quota exceeded for quota metric "
    "'generate_requests_per_model_per_day' and limit '1500'"
)
SAMPLE_PER_MINUTE_ERROR = (
    "429 RESOURCE_EXHAUSTED: Quota exceeded for quota metric "
    "'generate_requests_per_model_per_minute' and limit '15'"
)


if __name__ == "__main__":
    async def _demo() -> None:
        b = TokenBucket(rpm=120.0, burst=3.0)
        t0 = time.monotonic()
        for i in range(6):
            await b.acquire()
            print(f"  call {i+1} at +{time.monotonic() - t0:.2f}s  state={b.stats()}")

    asyncio.run(_demo())
    print()
    print("daily quota detection:")
    print("  daily error  ->", is_daily_quota_error(Exception(SAMPLE_DAILY_QUOTA_ERROR)))
    print("  per-min err  ->", is_daily_quota_error(Exception(SAMPLE_PER_MINUTE_ERROR)))
