"""Private in-memory clipboard for the isolated desktop (system clipboard untouched)."""

from __future__ import annotations

import threading


class PrivateClipboard:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._text: str = ""

    def get(self) -> str:
        with self._lock:
            return self._text

    def set(self, text: str) -> None:
        with self._lock:
            self._text = str(text)
