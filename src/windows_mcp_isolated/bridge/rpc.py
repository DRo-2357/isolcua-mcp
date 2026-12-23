"""Synchronous request/response RPC over a PipeTransport."""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from windows_mcp_isolated.bridge.pipe import PipeTransport
from windows_mcp_isolated.bridge.protocol import KIND_BINARY, KIND_JSON
from windows_mcp_isolated.errors import (
    IPC_PROTOCOL_ERROR,
    IPC_TIMEOUT,
    WORKER_CRASHED,
    WMISError,
    from_worker_error,
)


@dataclass
class PendingRequest:
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: WMISError | None = None
    done: bool = False

    def set_result(self, value: Any) -> None:
        self.result = value
        self.done = True
        self.event.set()

    def set_error(self, error: WMISError) -> None:
        self.error = error
        self.done = True
        self.event.set()


class RpcClient:
    """Thread-safe client: one reader thread dispatches responses to callers."""

    def __init__(
        self,
        transport: PipeTransport,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._transport = transport
        self._on_event = on_event
        self._lock = threading.RLock()
        self._pending: dict[int, PendingRequest] = {}
        self._ids = itertools.count(1)
        self._closed = False
        self._hello_event = threading.Event()
        self.hello: dict[str, Any] | None = None
        self.close_reason: WMISError | None = None
        self._reader = threading.Thread(target=self._read_loop, name="wm-isolated-rpc-reader", daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while True:
                kind, value = self._transport.recv_message()
                if kind == KIND_JSON:
                    message: dict[str, Any] = value
                    msg_type = message.get("type")
                    if msg_type == "hello":
                        with self._lock:
                            self.hello = message
                        self._hello_event.set()
                        continue
                    if msg_type == "event":
                        if self._on_event is not None:
                            try:
                                self._on_event(message)
                            except Exception:
                                pass
                        continue
                    req_id = message.get("id")
                    if req_id is None:
                        continue
                    with self._lock:
                        pending = self._pending.pop(int(req_id), None)
                    if pending is None:
                        continue
                    if message.get("ok"):
                        pending.set_result(message.get("result"))
                    else:
                        pending.set_error(from_worker_error(message.get("error") or {}))
                elif kind == KIND_BINARY:
                    meta, data = value
                    req_id = meta.get("id")
                    if req_id is None:
                        continue
                    with self._lock:
                        pending = self._pending.pop(int(req_id), None)
                    if pending is not None:
                        pending.set_result({"meta": meta, "data": data})
        except Exception as exc:
            reason = WMISError(WORKER_CRASHED, f"Worker pipe closed: {exc}")
            self._mark_closed(reason)

    def _mark_closed(self, reason: WMISError) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.close_reason = reason
            pending = list(self._pending.values())
            self._pending.clear()
        self._hello_event.set()
        for item in pending:
            item.set_error(reason)
        try:
            self._transport.close()
        except Exception:
            pass

    def wait_hello(self, timeout: float) -> dict[str, Any]:
        if not self._hello_event.wait(timeout):
            raise WMISError(IPC_TIMEOUT, f"Worker did not send hello within {timeout:.1f}s")
        if self.hello is None:
            raise self.close_reason or WMISError(WORKER_CRASHED, "Worker closed before hello")
        return self.hello

    @property
    def is_closed(self) -> bool:
        return self._closed

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        mutating: bool = False,
    ) -> Any:
        with self._lock:
            if self._closed:
                raise self.close_reason or WMISError(WORKER_CRASHED, "Worker connection is closed")
            req_id = next(self._ids)
            pending = PendingRequest()
            self._pending[req_id] = pending
        message = {
            "id": req_id,
            "method": method,
            "params": params or {},
            "timeout_ms": int(timeout * 1000),
            "mutating": mutating,
        }
        try:
            self._transport.send_json(message)
        except Exception as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise WMISError(WORKER_CRASHED, f"Failed to send request to worker: {exc}") from exc
        if not pending.event.wait(timeout):
            with self._lock:
                self._pending.pop(req_id, None)
            try:
                self._transport.send_json({"id": req_id, "cancel": True})
            except Exception:
                pass
            raise WMISError(IPC_TIMEOUT, f"Worker request '{method}' timed out after {timeout:.1f}s")
        if pending.error is not None:
            raise pending.error
        return pending.result

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self._closed:
                return
            req_id = next(self._ids)
        self._transport.send_json({"id": req_id, "method": method, "params": params or {}})

    def close(self, reason: str = "closed by controller") -> None:
        self._mark_closed(WMISError(WORKER_CRASHED, reason))
