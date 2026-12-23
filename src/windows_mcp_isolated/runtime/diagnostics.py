"""Render-pipeline counters and latency samples (observability).

The render pipeline used to be invisible in the logs: preview frames were never
logged, dropped ``preview.capture`` requests were dropped silently, and per-frame
``timings_ms`` only reached frame metadata. This module keeps cheap in-process
counters plus bounded latency samples so the worker can answer
``preview.diagnostics`` and emit rate-limited log summaries.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

LATENCY_KEYS = ("frame", "capture", "encode", "compose", "helper_request")


class Diagnostics:
    """Thread-safe counters, gauges and bounded latency samples."""

    def __init__(self, *, sample_size: int = 240) -> None:
        self._lock = threading.RLock()
        self._counters: dict[str, int] = {}
        self._gauges: dict[str, Any] = {}
        self._samples: dict[str, deque[float]] = {
            key: deque(maxlen=sample_size) for key in LATENCY_KEYS
        }
        self._started_at = time.monotonic()

    # ------------------------------------------------------------------
    def inc(self, name: str, value: int = 1) -> None:
        with self._lock:
            self._counters[name] = int(self._counters.get(name, 0)) + int(value)

    def set(self, name: str, value: Any) -> None:
        with self._lock:
            self._gauges[name] = value

    def observe(self, name: str, ms: float) -> None:
        with self._lock:
            bucket = self._samples.get(name)
            if bucket is None:
                bucket = self._samples[name] = deque(maxlen=240)
            bucket.append(float(ms))

    def counter(self, name: str) -> int:
        with self._lock:
            return int(self._counters.get(name, 0))

    # ------------------------------------------------------------------
    @staticmethod
    def _percentile(values: list[float], fraction: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
        return float(ordered[index])

    def latency(self, name: str) -> dict[str, float]:
        with self._lock:
            values = list(self._samples.get(name) or ())
        if not values:
            return {"count": 0, "p50": 0.0, "p95": 0.0, "max": 0.0, "mean": 0.0}
        return {
            "count": len(values),
            "p50": round(self._percentile(values, 0.50), 2),
            "p95": round(self._percentile(values, 0.95), 2),
            "max": round(max(values), 2),
            "mean": round(sum(values) / len(values), 2),
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            sample_keys = list(self._samples.keys())
            uptime = time.monotonic() - self._started_at
        latency = {key: self.latency(key) for key in sample_keys}
        return {
            "uptime_s": round(uptime, 1),
            "counters": counters,
            "gauges": gauges,
            "latency_ms": latency,
        }


__all__ = ["Diagnostics", "LATENCY_KEYS"]
