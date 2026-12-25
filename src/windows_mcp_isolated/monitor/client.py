"""Loopback WebSocket/HTTP client for the standalone monitor window."""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request

from PySide6.QtCore import QObject, Signal
from websockets.sync.client import connect as ws_connect

logger = logging.getLogger("wmis.monitor.client")


class PreviewClient(QObject):
    """Owns the authenticated loopback connection; emits Qt signals to the GUI thread."""

    state_received = Signal(dict)
    frame_received = Signal(dict, bytes)
    input_error = Signal(str, str)
    control_error = Signal(str, str)
    action_result = Signal(str, bool, dict)
    connection_changed = Signal(bool, int)

    def __init__(self, port: int, token: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.port = int(port)
        self.token = token
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws?token={token}"
        self.http_url = f"http://127.0.0.1:{self.port}/api/control"
        self._out: queue.Queue[dict | None] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="wmis-monitor-ws", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._out.put(None)

    def send_json(self, message: dict) -> None:
        if not self._stop.is_set():
            self._out.put(message)

    def set_viewer_active(self, active: bool) -> None:
        self.set_viewer_target(active, "isolated", None)

    def set_viewer_target(self, active: bool, route: str, share_id: str | None = None) -> None:
        # Accept both the new explicit route names and the legacy source names.
        mapped = {
            "isolated": "isolated",
            "shared": "shared",
            "vdd": "vdd",
            "desktop": "isolated",
        }.get(str(route or "isolated").lower(), "isolated")
        message: dict = {"type": "viewer", "active": bool(active), "route": mapped}
        if mapped in {"shared", "vdd"} and share_id:
            message["share_id"] = str(share_id)
        self.send_json(message)

    def set_resolution(self, resolution: str) -> None:
        self.send_json({"type": "resolution", "resolution": resolution})

    def post_control(self, action: str, *, timeout: float = 10.0, **extra: object) -> None:
        """Run a user-authorized control action over loopback HTTP off the GUI thread."""

        def _run() -> None:
            payload = {"action": action, **extra}
            request = urllib.request.Request(
                self.http_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Preview-Token": self.token},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(request, timeout=timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                status = data.get("status")
                if data.get("ok") and isinstance(status, dict):
                    self.state_received.emit(status)
                self.action_result.emit(action, bool(data.get("ok")), data)
            except urllib.error.HTTPError as exc:
                data: dict = {}
                try:
                    data = json.loads(exc.read().decode("utf-8"))
                except Exception:
                    data = {"ok": False, "error": f"HTTP {exc.code}"}
                data.setdefault("ok", False)
                self.action_result.emit(action, False, data)
            except Exception as exc:
                logger.warning("control action %s failed: %s", action, exc)
                self.action_result.emit(action, False, {"ok": False, "error": str(exc)})

        threading.Thread(target=_run, name=f"wmis-monitor-action-{action}", daemon=True).start()

    def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                with ws_connect(
                    f"{self.ws_url}&vid=monitor-{self.port}",
                    proxy=None,
                    legacy=True,
                    open_timeout=4,
                    max_size=None,
                ) as ws:
                    failures = 0
                    self.connection_changed.emit(True, 0)
                    pending_meta: dict | None = None
                    last_ping = time.monotonic()
                    # Send any already queued viewer/input state promptly after connecting.
                    while not self._stop.is_set():
                        self._flush_out(ws)
                        try:
                            message = ws.recv(timeout=0.05)
                        except TimeoutError:
                            if time.monotonic() - last_ping >= 2.0:
                                ws.send(json.dumps({"type": "ping", "ts": time.time()}))
                                last_ping = time.monotonic()
                            continue
                        if isinstance(message, bytes):
                            if pending_meta is not None:
                                self.frame_received.emit(pending_meta, message)
                                pending_meta = None
                            continue
                        try:
                            data = json.loads(message)
                        except Exception:
                            continue
                        kind = data.get("type")
                        if kind == "frame_meta":
                            inner = data.get("meta")
                            pending_meta = dict(inner) if isinstance(inner, dict) else data
                        elif kind == "state":
                            payload = data.get("data")
                            if isinstance(payload, dict):
                                self.state_received.emit(payload)
                        elif kind == "input_error" or kind == "control_error":
                            self.input_error.emit(
                                str(data.get("code") or "ERROR"),
                                str(data.get("message") or "操作失败"),
                            )
            except Exception as exc:
                if not self._stop.is_set():
                    logger.info("monitor websocket disconnected: %s", exc)
            finally:
                # Drop anything that cannot be delivered until the next connection.
                try:
                    while True:
                        self._out.get_nowait()
                except queue.Empty:
                    pass
            if self._stop.is_set():
                break
            failures += 1
            self.connection_changed.emit(False, failures)
            self._stop.wait(min(0.4 + 0.2 * failures, 1.5))

    def _flush_out(self, ws) -> None:
        while True:
            try:
                item = self._out.get_nowait()
            except queue.Empty:
                return
            if item is None:
                self._stop.set()
                return
            try:
                ws.send(json.dumps(item, ensure_ascii=False))
            except Exception:
                self._out.put(item)
                raise
