"""Dedicated preview frame channel (worker -> controller).

Frames used to travel on the same pipe as tool responses: a 300 KB JPEG blocked
every JSON reply behind it (head-of-line blocking), a stalled controller blocked
the worker's writer thread forever, and the controller had to poll
``preview.capture`` with a timeout, which produced a timeout storm whenever the
worker was saturated.

The frame channel fixes all three:

* frames get their own one-way pipe, so tool RPC stays responsive;
* the worker *pushes* frames while the preview is active, so there is nothing to
  time out or drop on the request side;
* writes are bounded: if the peer stops draining, the channel closes itself
  (``CancelIoEx`` + ``CloseHandle`` interrupts the blocked write) and the session
  falls back to the request/response path;
* the reader keeps only the newest frame, so a slow consumer never accumulates a
  backlog.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from windows_mcp_isolated.bridge.pipe import PipeTransport
from windows_mcp_isolated.bridge.protocol import KIND_BINARY, encode_binary_frame
from windows_mcp_isolated.errors import IPC_TIMEOUT, WMISError

logger = logging.getLogger("wmis.frames")

DEFAULT_WRITE_TIMEOUT_S = 2.0


class FrameChannelWriter:
    """Worker side: serialized frame writes with a hard timeout."""

    def __init__(self, transport: PipeTransport, *, write_timeout: float = DEFAULT_WRITE_TIMEOUT_S) -> None:
        self._transport = transport
        self._write_timeout = max(0.1, float(write_timeout))
        self._lock = threading.Lock()
        self._closed = False
        self._last_error: str | None = None

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def send(self, meta: dict[str, Any], data: bytes, *, timeout: float | None = None) -> bool:
        """Write one frame. Returns False when the channel is unusable."""
        if self._closed:
            return False
        budget = self._write_timeout if timeout is None else max(0.1, float(timeout))
        payload = encode_binary_frame(meta, data)
        done = threading.Event()
        outcome: dict[str, Any] = {}

        def _write() -> None:
            try:
                self._transport.send_raw(payload)
                outcome["ok"] = True
            except Exception as exc:  # pragma: no cover - transport failure
                outcome["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                done.set()

        with self._lock:
            if self._closed:
                return False
            writer = threading.Thread(target=_write, name="wmis-frame-write", daemon=True)
            writer.start()
            if not done.wait(budget):
                # The peer stopped draining: interrupt the blocked write and retire the channel.
                self._last_error = f"frame write timed out after {budget:.1f}s"
                self._close_locked()
                logger.warning("frame channel write timed out; channel closed")
                return False
        if outcome.get("ok"):
            return True
        self._last_error = str(outcome.get("error") or "frame write failed")
        self._close_locked()
        return False

    def _close_locked(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._transport.close()
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()


class FrameChannelReader:
    """Controller side: background reader that keeps only the newest frame."""

    def __init__(
        self,
        transport: PipeTransport,
        *,
        on_frame: Callable[[dict[str, Any], bytes], None] | None = None,
        name: str | None = None,
    ) -> None:
        self._transport = transport
        self._on_frame = on_frame
        self.name = name
        self._condition = threading.Condition()
        self._latest: dict[str, Any] | None = None
        self._seq = 0
        self._returned_seq = 0
        self._closed = False
        self._last_error: str | None = None
        self._thread = threading.Thread(target=self._read_loop, name="wmis-frame-reader", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------
    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def _read_loop(self) -> None:
        try:
            while True:
                kind, value = self._transport.recv_message()
                if kind != KIND_BINARY:
                    continue
                meta, data = value
                with self._condition:
                    self._seq += 1
                    self._latest = {"meta": meta, "data": data, "seq": self._seq, "ts": time.time()}
                    self._condition.notify_all()
                if self._on_frame is not None:
                    try:
                        self._on_frame(meta, data)
                    except Exception:
                        pass
        except Exception as exc:
            with self._condition:
                self._closed = True
                self._last_error = f"{type(exc).__name__}: {exc}"
                self._condition.notify_all()
            logger.debug("frame channel reader ended: %s", exc)

    # ------------------------------------------------------------------
    def next_frame(self, timeout: float = 1.2) -> dict[str, Any]:
        """Wait for a frame newer than the last one returned.

        Raises ``IPC_TIMEOUT`` when nothing arrives in time; a frame that arrived
        before the call is returned only if it has not been consumed yet.
        """
        deadline = time.monotonic() + max(0.01, float(timeout))
        with self._condition:
            while True:
                latest = self._latest
                if latest is not None and int(latest["seq"]) > self._returned_seq:
                    self._returned_seq = int(latest["seq"])
                    return {"meta": dict(latest["meta"]), "data": latest["data"]}
                if self._closed:
                    raise WMISError(IPC_TIMEOUT, f"Frame channel closed: {self._last_error}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WMISError(IPC_TIMEOUT, f"No preview frame within {timeout:.1f}s")
                self._condition.wait(min(remaining, 0.25))

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        try:
            self._transport.close()
        except Exception:
            pass


__all__ = ["FrameChannelReader", "FrameChannelWriter", "DEFAULT_WRITE_TIMEOUT_S"]
