"""Per-session Snapshot label cache (label -> element/point at a snapshot epoch)."""

from __future__ import annotations

import threading
from typing import Any

from windows_mcp_isolated.errors import LABEL_NOT_FOUND, LABEL_STALE, WMISError


class SnapshotCache:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._epoch = 0
        self._labels: dict[int, dict[str, Any]] = {}

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    def replace(self, labels: dict[int, dict[str, Any]]) -> int:
        with self._lock:
            self._epoch += 1
            self._labels = dict(labels)
            return self._epoch

    def clear(self) -> None:
        with self._lock:
            self._labels = {}
            self._epoch += 1

    def resolve(self, label: int) -> dict[str, Any]:
        try:
            key = int(label)
        except Exception as exc:
            raise ValueError(f"Invalid label: {label!r}") from exc
        with self._lock:
            entry = self._labels.get(key)
        if entry is None:
            raise WMISError(
                LABEL_NOT_FOUND,
                f"Label {key} was not found in the latest Snapshot.",
                hint="Call Snapshot and use a label from its output.",
            )
        return dict(entry)

    def get_all(self) -> dict[int, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._labels.items()}
