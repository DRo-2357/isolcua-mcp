"""Loopback-only preview page, on-demand frame stream, control & input API."""

from __future__ import annotations

import asyncio
import atexit
import hashlib
from collections import deque

import cv2
import json
import logging
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from windows_mcp_isolated.config import PREVIEW_RESOLUTIONS, Settings
from windows_mcp_isolated.controller.preview_broker import PreviewBroker
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.errors import VDD_RESTORE_FAILED, WMISError

logger = logging.getLogger("wmis.preview")

ROUTE_ISOLATED = "isolated"
ROUTE_SHARED = "shared"
ROUTE_VDD = "vdd"
PREVIEW_ROUTES = {ROUTE_ISOLATED, ROUTE_SHARED, ROUTE_VDD}
PREVIEW_ERROR_THROTTLE_S = 10.0


def _session_share_id(session: Any) -> str:
    """Return the preview/frame key for any shared or VDD session."""
    value = getattr(session, "share_id", None)
    if value:
        return str(value)
    value = getattr(session, "session_id", None)
    return str(value) if value else ""


def _shared_session_is_vdd(session: Any) -> bool:
    """Classify a SharedDesktopManager session (Route 2 window vs legacy full-display)."""
    route_attr = getattr(session, "route", None)
    if callable(route_attr):
        try:
            route_attr = route_attr()
        except Exception:
            route_attr = None
    if str(route_attr or "") == "shared-vdd":
        return True
    if str(getattr(session, "share_mode", "") or "") == "virtual-display":
        return True
    return bool(getattr(session, "virtual_display", False))


def _frame_route(meta: dict[str, Any]) -> str:
    if (
        str(meta.get("route") or "") == "shared-vdd"
        or str(meta.get("share_mode") or "") == "virtual-display"
        or bool(meta.get("virtual_display"))
    ):
        return ROUTE_VDD
    return ROUTE_SHARED


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _disable_power_throttling() -> None:
    """Opt this process out of Windows EcoQoS execution-speed throttling.

    When Edge/video plays in the background, Windows can throttle this controller
    process to efficiency cores (measured: 1080p JPEG encode 6 ms on a P-core vs
    ~25 ms on an E-core).  Disabling PROCESS_POWER_THROTTLING_EXECUTION_SPEED keeps
    normal priority while restoring real-time capture/preview throughput.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        class _State(ctypes.Structure):
            _fields_ = [
                ("Version", ctypes.c_ulong),
                ("ControlMask", ctypes.c_ulong),
                ("StateMask", ctypes.c_ulong),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=False)
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        k32.SetProcessInformation.restype = ctypes.c_int
        state = _State(1, 1, 0)  # Version=1, ControlMask=EXECUTION_SPEED, StateMask=off
        k32.SetProcessInformation(k32.GetCurrentProcess(), 4, ctypes.byref(state), ctypes.sizeof(state))
    except Exception:
        pass
    try:
        # Avoid OpenCV pool contention between the WGC callback and preview resizing;
        # single-thread resize/encode still fits comfortably in the 33 ms budget.
        cv2.setNumThreads(1)
    except Exception:
        pass


def _precise_event_wait(event: threading.Event, timeout: float) -> bool:
    """Wait until the deadline without Windows ``Event.wait`` timer quantization.

    On this Windows build ``Event.wait(0.033)`` can block for ~46 ms (three 15.6 ms
    scheduler quanta), capping a 30 fps loop at ~21 fps.  ``time.sleep`` is accurate
    to the millisecond here.  Wakeups for subscription changes are still bounded by
    the frame interval (or 200 ms max), and the next loop iteration handles them.
    """
    if event.is_set():
        return True
    wait_s = max(0.0, float(timeout))
    if wait_s > 0.0:
        time.sleep(wait_s)
    return event.is_set()


class PreviewServer:
    def __init__(self, session: IsolationSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.token = secrets.token_urlsafe(32)
        self.port = int(settings.preview_port) if settings.preview_port else _find_free_port()
        self.url = f"http://127.0.0.1:{self.port}/?token={self.token}"
        self.broker = PreviewBroker(session, settings)
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clients: dict[str, WebSocket] = {}
        self._clients_lock = threading.RLock()
        self._frame_states: dict[str, dict[str, Any]] = {}
        self._viewer_sources: dict[str, dict[str, Any]] = {}
        self._shared_latest: dict[str, tuple[dict[str, Any], bytes]] = {}
        self._shared_seq: dict[str, int] = {}
        self._shared_wake = threading.Event()
        self._shared_resend = False
        self._stop_event = threading.Event()
        self._listener = self._on_session_event
        self._started = False
        self._html = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
        self._input_queue: queue.Queue[tuple[str, WebSocket, dict[str, Any]] | None] = queue.Queue()
        self._input_thread: threading.Thread | None = None
        self._shared_preview_thread: threading.Thread | None = None
        self._monitor_lock = threading.RLock()
        self._monitor_proc: subprocess.Popen[bytes] | None = None
        self._monitor_sid: str | None = None
        self._vdd_monitor_running = False
        self._monitor_watch_thread: threading.Thread | None = None
        self._atexit_registered = False
        self._preview_error_state: dict[str, tuple[float, int]] = {}
        self.broker.add_frame_listener(self._on_broker_frame)
        self.broker.add_status_listener(self._on_broker_status)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        _disable_power_throttling()
        app = Starlette(
            routes=[
                Route("/", self._index, methods=["GET"]),
                Route("/api/status", self._api_status, methods=["GET"]),
                Route("/api/control", self._api_control, methods=["POST"]),
                WebSocketRoute("/ws", self._ws),
            ]
        )
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        self._server = server
        self._thread = threading.Thread(target=server.run, name="wmis-preview-uvicorn", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 6.0
        while not server.started and time.monotonic() < deadline:
            if not self._thread.is_alive():
                break
            time.sleep(0.05)
        if not server.started:
            raise RuntimeError("Preview server failed to start on 127.0.0.1")
        url_file = self.settings.runtime_path / "preview-url.txt"
        url_file.write_text(self.url + "\n", encoding="utf-8")
        self._started = True
        self.session.add_listener(self._listener)
        self.session.set_preview_info(ready=True, port=self.port, url_file=str(url_file))
        self.broker._sync_session_status()
        self._input_thread = threading.Thread(target=self._input_loop, name="wmis-preview-input-worker", daemon=True)
        self._input_thread.start()
        self._shared_preview_thread = threading.Thread(target=self._shared_preview_loop, name="wmis-shared-preview", daemon=True)
        self._shared_preview_thread.start()
        # Crash recovery + on-demand VDD lifecycle: no monitor runs yet at server start,
        # so any leftover virtual display from a previous crash is detached first.
        try:
            reconcile_result = self.session.display_lifecycle.reconcile_startup()
            if isinstance(reconcile_result, dict) and reconcile_result.get("ok") is False:
                logger.warning("VDD startup reconcile incomplete: %s", reconcile_result.get("error") or reconcile_result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VDD startup reconcile failed: %s", exc)
        try:
            atexit.register(self._atexit_cleanup)
            self._atexit_registered = True
        except Exception:
            pass
        self._monitor_watch_thread = threading.Thread(target=self._monitor_watch_loop, name="wmis-monitor-watch", daemon=True)
        self._monitor_watch_thread.start()
        print(f"[isolcua-mcp] Preview: {self.url}", file=sys.stderr, flush=True)
        logger.info("preview server started on 127.0.0.1:%s (on-demand rendering)", self.port)

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        # Release virtual-desktop sessions (restore migrated windows) and detach VDD
        # before/while the monitor exits; _terminate_monitor then ends the process.
        try:
            self._set_monitor_lifecycle(False, force_detach=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VDD detach on preview stop failed: %s", exc)
        self._terminate_monitor()
        if self._atexit_registered:
            try:
                atexit.unregister(self._atexit_cleanup)
            except Exception:
                pass
            self._atexit_registered = False
        try:
            self.broker.shutdown()
        except Exception:
            pass
        try:
            self._input_queue.put_nowait(None)
        except Exception:
            pass
        try:
            self.session.remove_listener(self._listener)
        except Exception:
            pass
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self._input_thread is not None:
            self._input_thread.join(timeout=2.0)
        if self._shared_preview_thread is not None:
            self._shared_preview_thread.join(timeout=2.0)
        self.session.set_preview_info(ready=False, port=None, url_file=None)
        try:
            url_file = self.settings.runtime_path / "preview-url.txt"
            if url_file.exists() and url_file.read_text(encoding="utf-8").strip() == self.url:
                url_file.unlink(missing_ok=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # HTTP auth / handlers
    # ------------------------------------------------------------------
    def _authorized(self, request: Request) -> bool:
        token = request.query_params.get("token") or request.headers.get("x-preview-token")
        return bool(token) and secrets.compare_digest(token, self.token)

    def _status_payload(self) -> dict[str, Any]:
        status = self.session.status()
        preview = dict(status.get("preview") or {})
        preview.update(self.broker.status())
        status["preview"] = preview
        status["monitor"] = self._monitor_runtime_status()
        return status

    def _monitor_runtime_status(self) -> dict[str, Any]:
        """Expose whether the monitor process is running (used by CLI shutdown wait)."""
        if not self.settings.monitor:
            return {"running": False, "pid": None}
        with self._monitor_lock:
            proc = self._monitor_proc
        if proc is None:
            return {"running": False, "pid": None}
        try:
            running = proc.poll() is None
        except Exception:
            running = False
        if not running:
            return {"running": False, "pid": None}
        return {"running": True, "pid": getattr(proc, "pid", None)}

    def _record_cli_shutdown(self, *, ok: bool, duration_ms: float, result: Any) -> None:
        """Audit a CLI-triggered stop without ever recording the preview token."""
        summary = ""
        if isinstance(result, dict):
            if result.get("state") is not None:
                summary = f"state={result.get('state')}"
            elif result.get("code") is not None:
                summary = f"code={result.get('code')}"
        elif result is not None:
            summary = str(result)[:80]
        try:
            self.session.record_action(
                "IsolCUA:cli_shutdown",
                "action=stop, source=cli",
                ok=bool(ok),
                duration_ms=float(duration_ms),
                result_summary=summary,
            )
        except Exception:
            pass
        try:
            logging.getLogger("wmis.controller").info(
                "IsolCUA:cli_shutdown action=stop source=cli ok=%s duration_ms=%.1f %s",
                bool(ok),
                float(duration_ms),
                summary,
            )
        except Exception:
            pass

    async def _index(self, request: Request) -> HTMLResponse:
        if not self._authorized(request):
            return HTMLResponse("Forbidden: missing or invalid preview token.", status_code=403)
        return HTMLResponse(self._html)

    async def _api_status(self, request: Request) -> JSONResponse:
        if not self._authorized(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return JSONResponse({"status": self._status_payload(), "actions": self.session.get_actions()})

    async def _api_control(self, request: Request) -> JSONResponse:
        token = request.headers.get("x-preview-token") or request.query_params.get("token")
        if not token or not secrets.compare_digest(token, self.token):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        received_at = time.time()
        started_perf = time.perf_counter()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
        action = str((body or {}).get("action") or "").lower()
        payload = body or {}
        approval_source = str(payload.get("source") or "user_api")
        if approval_source not in {"user_click", "user_api"}:
            approval_source = "user_api"
        cli_source = str(request.headers.get("x-isolcua-source") or "").strip().lower() == "cli"

        def _share_action(fn: Any) -> Any:
            def _run() -> Any:
                result = fn()
                self.session.notify_state()
                return result
            return _run

        actions = {
            "pause": self.session.pause,
            "resume": self.session.resume,
            "stop": _share_action(lambda: self.session.stop()),
            "cleanup": self.session.cleanup,
            "takeover": self.session.takeover,
            "release": self.session.release_control,
            "approve_control": lambda: self.session.approve_control(payload.get("request_id")),
            "deny_control": lambda: self.session.deny_control(payload.get("request_id")),
            "set_resolution": lambda: self.session.set_preview_resolution(str(payload.get("resolution") or "")),
            "set_preview_fps": lambda: self.session.set_preview_fps(payload.get("fps")),
            "monitor_visibility": _share_action(lambda: self.session.set_monitor_visible(bool(payload.get("visible")))),
            # User-only shared-window controls. AI cannot approve its own share request.
            "approve_share": _share_action(
                lambda: self.session.shared.approve_share(payload.get("request_id"), source=approval_source)
            ),
            "deny_share": _share_action(lambda: self.session.shared.deny_share(payload.get("request_id"))),
            "revoke_share": _share_action(lambda: self.session.shared.revoke_share(payload.get("share_id") or None)),
            "resume_share": _share_action(lambda: self.session.shared.resume_share(payload.get("share_id") or None)),
            # Route 3 virtual desktop permissions (whole virtual display, not a window share).
            "approve_vdd": _share_action(
                lambda: self.session.virtual_desktop.approve_request(payload.get("request_id"), source=approval_source)
            ),
            "deny_vdd": _share_action(lambda: self.session.virtual_desktop.deny_request(payload.get("request_id"))),
            "revoke_vdd": _share_action(lambda: self._revoke_vdd(payload.get("session_id") or payload.get("share_id") or None)),
            "resume_vdd": _share_action(
                lambda: self.session.virtual_desktop.resume_session(payload.get("session_id") or payload.get("share_id") or None)
            ),
            "request_vdd": _share_action(
                lambda: self.session.virtual_desktop.request_virtual_desktop(
                    scope=str(payload.get("scope") or "observe"),
                    reason=str(payload.get("reason") or ""),
                    **self._window_selection_kwargs(payload),
                )
            ),
            "attach_vdd_window": _share_action(
                lambda: self.session.virtual_desktop.attach_window(
                    scope=str(payload.get("scope") or "observe"),
                    reason=str(payload.get("reason") or ""),
                    **self._window_selection_kwargs(payload),
                )
            ),
            "detach_vdd_window": _share_action(
                lambda: self.session.virtual_desktop.detach_window(
                    session_id=(str(payload.get("session_id")) if payload.get("session_id") else None),
                    source=approval_source,
                    **self._window_selection_kwargs(payload),
                )
            ),
            # Request only (does not approve): lets local automation ask the user for a share;
            # approval stays with the user / consent countdown.
            "request_share": _share_action(
                lambda: self.session.shared.request_share(
                    str(payload.get("window_id") or ""),
                    str(payload.get("reason") or ""),
                    str(payload.get("scope") or "observe"),
                    str(payload.get("placement") or "auto"),
                )
            ),
            "shared_click": _share_action(lambda: self._shared_click(payload)),
            "shared_type": _share_action(lambda: self._shared_type(payload)),
            "shared_scroll": _share_action(lambda: self._shared_scroll(payload)),
        }
        handler = actions.get(action)
        if handler is None:
            return JSONResponse({"ok": False, "error": f"unsupported preview action: {action!r}"}, status_code=400)
        try:
            result = await asyncio.to_thread(handler)
            latency_ms = (time.perf_counter() - started_perf) * 1000.0
            logger.info(
                "control action=%s received=%.3f finished=%.3f latency_ms=%.1f ok=True",
                action,
                received_at,
                time.time(),
                latency_ms,
            )
            if action == "stop" and cli_source:
                self._record_cli_shutdown(ok=True, duration_ms=latency_ms, result=result)
            response: dict[str, Any] = {"ok": True, "status": self._status_payload()}
            if result is not None:
                response["result"] = result
            return JSONResponse(response)
        except Exception as exc:
            message = str(exc)
            code = getattr(exc, "code", "ERROR")
            latency_ms = (time.perf_counter() - started_perf) * 1000.0
            logger.warning(
                "control action=%s received=%.3f finished=%.3f latency_ms=%.1f ok=False code=%s error=%s",
                action,
                received_at,
                time.time(),
                latency_ms,
                code,
                message,
            )
            if action == "stop" and cli_source:
                self._record_cli_shutdown(ok=False, duration_ms=latency_ms, result={"error": message, "code": code})
            error_response: dict[str, Any] = {"ok": False, "error": message, "code": code}
            details = getattr(exc, "details", None)
            if details:
                error_response["details"] = details
            return JSONResponse(error_response, status_code=409)

    @staticmethod
    def _window_selection_kwargs(payload: dict[str, Any]) -> dict[str, Any]:
        """Pass through legacy window_id and/or batch window_ids to VirtualDesktopManager."""
        kwargs: dict[str, Any] = {}
        if payload.get("window_id"):
            kwargs["window_id"] = str(payload.get("window_id"))
        if payload.get("window_ids") is not None:
            kwargs["window_ids"] = payload.get("window_ids")
        return kwargs

    def _revoke_vdd(self, session_id: str | None) -> Any:
        result = self.session.virtual_desktop.revoke(session_id)
        if isinstance(result, dict) and result.get("ok") is False:
            raise WMISError(
                VDD_RESTORE_FAILED,
                "Could not restore every migrated window; the session was kept as restore_failed and can be retried.",
                details=result,
                retryable=True,
                hint="Check VirtualDesktop(action='status') and revoke again to retry.",
            )
        return result

    def _shared_id(self, payload: dict[str, Any]) -> str:
        sid = str(payload.get("share_id") or "")
        if sid:
            return sid
        sessions = self.session.shared.active_sessions()
        if not sessions:
            raise RuntimeError("No active shared window session.")
        return sessions[0].share_id

    def _shared_click(self, payload: dict[str, Any]) -> Any:
        mgr = self.session.shared
        sid = self._shared_id(payload)
        if payload.get("label") is not None:
            entry = mgr.resolve_label(sid, int(payload["label"]))
            x, y = int(entry["x"]), int(entry["y"])
        else:
            x, y = int(payload["x"]), int(payload["y"])
        return mgr.click(sid, x, y, button=str(payload.get("button") or "left"), clicks=int(payload.get("clicks") or 1))

    def _shared_type(self, payload: dict[str, Any]) -> Any:
        mgr = self.session.shared
        sid = self._shared_id(payload)
        if payload.get("label") is not None:
            entry = mgr.resolve_label(sid, int(payload["label"]))
            x, y = int(entry["x"]), int(entry["y"])
        else:
            x, y = int(payload["x"]), int(payload["y"])
        return mgr.type_text(
            sid, x, y, str(payload.get("text") or ""),
            clear=bool(payload.get("clear", False)),
            caret_position=str(payload.get("caret_position") or "idle"),
            press_enter=bool(payload.get("press_enter", False)),
        )

    def _shared_scroll(self, payload: dict[str, Any]) -> Any:
        mgr = self.session.shared
        sid = self._shared_id(payload)
        if payload.get("label") is not None:
            entry = mgr.resolve_label(sid, int(payload["label"]))
            x, y = int(entry["x"]), int(entry["y"])
        else:
            x, y = int(payload["x"]), int(payload["y"])
        return mgr.scroll(sid, x, y, horizontal=bool(payload.get("horizontal", False)), delta=int(payload.get("delta", -120)))

    # ------------------------------------------------------------------
    # WebSocket
    # ------------------------------------------------------------------
    async def _ws(self, websocket: WebSocket) -> None:
        token = websocket.query_params.get("token")
        if not token or not secrets.compare_digest(token, self.token):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        self._loop = asyncio.get_running_loop()
        viewer_id = websocket.query_params.get("vid") or secrets.token_hex(8)
        with self._clients_lock:
            self._clients[viewer_id] = websocket
            self._viewer_sources[viewer_id] = {
                "source": "desktop",
                "route": ROUTE_ISOLATED,
                "share_id": None,
                "active": False,
            }
        self.broker.viewer_connected(viewer_id, False)
        try:
            await self._send_json(websocket, {"type": "state", "data": self._status_payload()})
            await self._send_json(websocket, {"type": "actions", "data": self.session.get_actions()})
            await self._send_json(websocket, {"type": "hello", "viewerId": viewer_id})
            await self._send_latest_frame(websocket)
            while True:
                raw = await websocket.receive_text()
                try:
                    message = json.loads(raw)
                except Exception:
                    await self._send_json(websocket, {"type": "protocol_error", "message": "invalid JSON"})
                    continue
                msg_type = message.get("type")
                if msg_type == "viewer":
                    active = bool(message.get("active"))
                    share_id_raw = message.get("share_id")
                    share_id = str(share_id_raw) if share_id_raw else None
                    route_raw = str(message.get("route") or "").strip().lower()
                    if route_raw in PREVIEW_ROUTES:
                        route = route_raw
                    else:
                        # Backward compatibility: old clients send source="desktop"|"shared".
                        source = str(message.get("source") or "desktop").strip().lower()
                        if source == "shared":
                            route = ROUTE_VDD if self._is_vdd_share_id(share_id) else ROUTE_SHARED
                        else:
                            route = ROUTE_ISOLATED
                    if route == ROUTE_ISOLATED:
                        share_id = None
                    self._apply_viewer_subscription(viewer_id, active, route, share_id)
                    if active and route == ROUTE_ISOLATED:
                        # Frames are never reused, so a viewer that becomes visible must
                        # be handed the current picture instead of waiting for the next
                        # render (which may never come if the desktop is idle or stalled).
                        await self._send_latest_frame(websocket)
                    elif active and route in {ROUTE_SHARED, ROUTE_VDD}:
                        await self._send_latest_shared_frame(websocket, route, share_id)
                elif msg_type == "input":
                    payload = {k: v for k, v in message.items() if k != "type"}
                    self._input_queue.put((viewer_id, websocket, payload))
                elif msg_type == "resolution":
                    try:
                        await asyncio.to_thread(self.session.set_preview_resolution, str(message.get("resolution") or ""))
                        self._shared_wake.set()
                    except Exception as exc:
                        await self._send_json(
                            websocket,
                            {"type": "control_error", "code": getattr(exc, "code", "ERROR"), "message": str(exc)},
                        )
                elif msg_type == "fps":
                    try:
                        await asyncio.to_thread(self.session.set_preview_fps, message.get("fps"))
                        self._shared_wake.set()
                    except Exception as exc:
                        await self._send_json(
                            websocket,
                            {"type": "control_error", "code": getattr(exc, "code", "ERROR"), "message": str(exc)},
                        )
                elif msg_type == "ping":
                    await self._send_json(websocket, {"type": "pong", "ts": time.time()})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            with self._clients_lock:
                is_current = self._clients.get(viewer_id) is websocket
                if is_current:
                    self._clients.pop(viewer_id, None)
                    self._viewer_sources.pop(viewer_id, None)
            state = self._frame_states.get(viewer_id)
            if state is not None and state.get("websocket") is websocket:
                state["latest"] = None
                self._frame_states.pop(viewer_id, None)
            # A reconnect reuses the same viewer id: only the connection that is still
            # registered may retire the viewer, otherwise the new connection's pipeline
            # would be stopped (and restarted) while it is still streaming.
            if is_current:
                self.broker.viewer_disconnected(viewer_id)
                self._shared_wake.set()

    async def _send_json(self, websocket: WebSocket, message: dict[str, Any]) -> None:
        try:
            await websocket.send_json(message)
        except Exception:
            pass

    async def _send_latest_frame(self, websocket: WebSocket) -> None:
        """Hand the current newest desktop frame to one viewer (initial picture, not a resend loop)."""
        try:
            latest = self.broker.latest_frame()
        except Exception:
            latest = None
        if latest is None:
            return
        meta, jpeg = latest
        meta = dict(meta)
        meta.setdefault("source", "desktop")
        message = {
            "type": "frame_meta",
            "meta": meta,
            "seq": meta.get("seq"),
            "stale": False,
            "fullscreen": True,
            "source": "desktop",
            "fps_actual": meta.get("fps_actual"),
            "fps_target": meta.get("fps_target"),
            "sent_at": meta.get("sent_at"),
        }
        try:
            await websocket.send_json(message)
            await websocket.send_bytes(jpeg)
        except Exception:
            pass

    async def _send_latest_shared_frame(self, websocket: WebSocket, route: str, share_id: str | None) -> None:
        """Hand the newest cached shared/VDD frame matching a viewer's subscription."""
        match: tuple[dict[str, Any], bytes] | None = None
        match_seq = -1
        for sid, item in list(self._shared_latest.items()):
            meta, data = item
            if _frame_route(meta) != route:
                continue
            if share_id is not None and str(meta.get("share_id") or sid) != share_id:
                continue
            try:
                seq = int(meta.get("seq") or 0)
            except Exception:
                seq = 0
            if seq >= match_seq:
                match_seq = seq
                match = (meta, data)
        if match is None:
            return
        meta, data = match
        frame_message = {
            "type": "frame_meta",
            "meta": dict(meta),
            "seq": meta.get("seq"),
            "stale": bool(meta.get("stale")),
            "fullscreen": bool(meta.get("fullscreen", False)),
            "source": str(meta.get("source") or "shared"),
            "fps_actual": meta.get("fps_actual"),
            "fps_target": meta.get("fps_target"),
            "sent_at": meta.get("sent_at"),
        }
        frame_message["share_id"] = meta.get("share_id")
        try:
            await websocket.send_json(frame_message)
            await websocket.send_bytes(data)
        except Exception:
            pass

    def _log_preview_exception(self, key: str, exc: BaseException) -> None:
        """Rate-limited warning so preview failures are visible instead of silently spinning."""
        now = time.monotonic()
        last, suppressed = self._preview_error_state.get(key, (0.0, 0))
        if last == 0.0 or now - last >= PREVIEW_ERROR_THROTTLE_S:
            self._preview_error_state[key] = (now, 0)
            suffix = f" (suppressed {suppressed} repeats)" if suppressed else ""
            logger.warning(
                "shared preview failed sid=%s: %s: %s%s",
                key,
                type(exc).__name__,
                exc,
                suffix,
            )
        else:
            self._preview_error_state[key] = (last, suppressed + 1)

    def _isolated_available(self) -> bool:
        """True only while the hidden desktop can actually render frames."""
        gate = getattr(self.session, "gate", None)
        state = getattr(gate, "state", None)
        if state is not None:
            value = getattr(state, "value", state)
            return str(value) in {"running", "paused"}
        direct = getattr(self.session, "state", None)
        if direct is not None:
            value = getattr(direct, "value", direct)
            return str(value) in {"running", "paused"}
        try:
            return str(self.session.status().get("state") or "") in {"running", "paused"}
        except Exception:
            return False

    def _active_route_session_records(self) -> list[tuple[str, Any, Any]]:
        """Return active (route, manager, session) triples for shared and VDD sessions."""
        records: list[tuple[str, Any, Any]] = []
        shared_mgr = getattr(self.session, "shared", None)
        if shared_mgr is not None:
            for session in shared_mgr.active_sessions():
                route = ROUTE_VDD if _shared_session_is_vdd(session) else ROUTE_SHARED
                records.append((route, shared_mgr, session))
        vdd_mgr = getattr(self.session, "virtual_desktop", None)
        if vdd_mgr is not None:
            for session in vdd_mgr.active_sessions():
                records.append((ROUTE_VDD, vdd_mgr, session))
        return records

    def _is_vdd_share_id(self, share_id: str | None) -> bool:
        if not share_id:
            return False
        try:
            records = self._active_route_session_records()
        except Exception as exc:
            self._log_preview_exception("classify", exc)
            return False
        return any(route == ROUTE_VDD and _session_share_id(session) == share_id for route, _m, session in records)

    def _sync_broker_viewers(self) -> None:
        """Broker desktop rendering runs only for active isolated viewers while the desktop runs."""
        available = self._isolated_available()
        with self._clients_lock:
            entries = [
                (viewer_id, dict(sub))
                for viewer_id, sub in self._viewer_sources.items()
                if viewer_id in self._clients
            ]
        for viewer_id, sub in entries:
            want = bool(sub.get("active")) and sub.get("route") == ROUTE_ISOLATED and available
            self.broker.viewer_update(viewer_id, want)

    def _apply_viewer_subscription(self, viewer_id: str, active: bool, route: str, share_id: str | None) -> None:
        if route not in PREVIEW_ROUTES:
            route = ROUTE_ISOLATED
        source = "desktop" if route == ROUTE_ISOLATED else "shared"
        share_id = share_id if route in {ROUTE_SHARED, ROUTE_VDD} and share_id else None
        with self._clients_lock:
            self._viewer_sources[viewer_id] = {
                "source": source,
                "route": route,
                "share_id": share_id,
                "active": bool(active),
            }
        # Desktop capture runs only while a visible viewer is subscribed to the isolated
        # desktop AND that hidden desktop is actually running/paused; a VDD-only session
        # (hidden desktop idle) must never start the broker and fail with ISOLATION_NOT_STARTED.
        self.broker.viewer_update(viewer_id, bool(active) and route == ROUTE_ISOLATED and self._isolated_available())
        if route != ROUTE_ISOLATED:
            state = self._frame_states.get(viewer_id)
            if state is not None:
                state["latest"] = None
        # A new shared/VDD subscription must receive the current picture even if the
        # window/display has not changed since the previous capture.
        self._shared_resend = True
        self._shared_wake.set()

    def _active_desktop_viewers_locked(self) -> list[tuple[str, WebSocket]]:
        return [
            (viewer_id, ws)
            for viewer_id, ws in self._clients.items()
            if (self._viewer_sources.get(viewer_id) or {}).get("active")
            and (self._viewer_sources.get(viewer_id) or {}).get("route") == ROUTE_ISOLATED
        ]

    def _active_shared_targets(self) -> tuple[dict[str, set[str]], dict[str, bool]]:
        targets: dict[str, set[str]] = {ROUTE_SHARED: set(), ROUTE_VDD: set()}
        wildcard: dict[str, bool] = {ROUTE_SHARED: False, ROUTE_VDD: False}
        with self._clients_lock:
            for viewer_id, sub in self._viewer_sources.items():
                if viewer_id not in self._clients or not sub.get("active"):
                    continue
                route = str(sub.get("route") or "")
                if route not in targets:
                    continue
                share_id = sub.get("share_id")
                if share_id:
                    targets[route].add(str(share_id))
                else:
                    wildcard[route] = True
        return targets, wildcard

    def _shared_viewer_ids_locked(self, share_id: str, route: str = ROUTE_SHARED) -> list[str]:
        ids: list[str] = []
        for viewer_id, sub in self._viewer_sources.items():
            if viewer_id not in self._clients:
                continue
            if not sub.get("active") or sub.get("route") != route:
                continue
            target = sub.get("share_id")
            if target in (None, share_id):
                ids.append(viewer_id)
        return ids

    # ------------------------------------------------------------------
    # Frame/state broadcasting
    # ------------------------------------------------------------------
    @staticmethod
    def _monitor_launch() -> tuple[list[str], int]:
        """Launch the monitor without any console window.

        A venv's ``python.exe`` is a console-subsystem redirector: even with
        DETACHED_PROCESS it can leave a visible black console host behind. Prefer the
        sibling GUI-subsystem ``pythonw.exe``; if unavailable, fall back to python.exe
        with CREATE_NO_WINDOW.
        """
        executable = Path(sys.executable).resolve()
        pythonw = executable.with_name("pythonw.exe")
        if pythonw.is_file():
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            return [str(pythonw), "-m", "windows_mcp_isolated.monitor"], flags
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return [str(executable), "-m", "windows_mcp_isolated.monitor"], flags

    def _monitor_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["WMIS_MONITOR_TOKEN"] = self.token
        env["WMIS_RUNTIME_DIR"] = str(self.settings.runtime_path)
        env["WMIS_MONITOR_PORT"] = str(self.port)
        env["WMIS_MONITOR_DEBUG"] = "1" if self.settings.monitor_debug else "0"
        return env

    def _terminate_monitor(self) -> None:
        with self._monitor_lock:
            proc, self._monitor_proc = self._monitor_proc, None
            self._monitor_sid = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _set_monitor_lifecycle(self, running: bool, *, force_detach: bool = False) -> None:
        if not self.settings.monitor:
            return
        if not running:
            if not force_detach and not self._vdd_monitor_running:
                return
            try:
                result = self.session.on_monitor_exited()
            except Exception as exc:  # noqa: BLE001
                logger.warning("VDD detach on monitor exit failed: %s", exc)
                self._vdd_monitor_running = False
                return
            if isinstance(result, dict) and result.get("restore_failed"):
                # Do not detach/disable the VDD while migrated windows failed to restore;
                # keep the display and device mounted so the session remains retryable.
                self._vdd_monitor_running = True
                logger.warning(
                    "VDD monitor exit kept display attached: restore_failed (%s)",
                    (result.get("last_release") or {}).get("error", ""),
                )
            else:
                self._vdd_monitor_running = False
            return
        self._vdd_monitor_running = True
        try:
            self.session.set_monitor_running(True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VDD attach for monitor failed: %s", exc)

    def _atexit_cleanup(self) -> None:
        try:
            self._set_monitor_lifecycle(False, force_detach=True)
        except Exception:
            pass

    def _monitor_watch_loop(self) -> None:
        """Detach VDD promptly if the monitor process exits/crashes without a stop event."""
        while not self._stop_event.wait(0.5):
            with self._monitor_lock:
                proc = self._monitor_proc
            if proc is None:
                continue
            try:
                exited = proc.poll() is not None
            except Exception:
                exited = True
            if not exited:
                continue
            with self._monitor_lock:
                if self._monitor_proc is not proc:
                    continue
                self._monitor_proc = None
                self._monitor_sid = None
            logger.info("monitor process exited unexpectedly; detaching virtual display")
            try:
                self._set_monitor_lifecycle(False, force_detach=True)
            except Exception:
                pass
            try:
                self.session.notify_state()
            except Exception:
                pass

    def _sync_vdd_display_lifecycle(self, needed: bool) -> None:
        """Attach the VDD when VDD work needs it; otherwise detach it but keep the monitor.

        Detaching the virtual display is independent from terminating the monitor
        process: Route 1 / Route 2 can keep the monitor window open while no VDD
        session/request/approval remains.
        """
        try:
            if needed:
                if not self._vdd_monitor_running:
                    self._vdd_monitor_running = True
                    self.session.set_monitor_running(True)
                else:
                    self.session.sync_virtual_desktop_display(True)
            else:
                self.session.sync_virtual_desktop_display(False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VDD display lifecycle sync failed: %s", exc)

    def _ensure_monitor(self, status: dict[str, Any]) -> None:
        if not self.settings.monitor:
            return
        state = str(status.get("state") or "")
        sid = status.get("session_id")
        shared = status.get("shared") or {}
        vdd = status.get("virtual_desktop")
        vdd_present = isinstance(vdd, dict) and bool(vdd)
        vdd = vdd if isinstance(vdd, dict) else {}
        vdd_sessions = list(vdd.get("sessions") or [])
        vdd_approval = vdd.get("approval") if isinstance(vdd.get("approval"), dict) else None
        vdd_pending = bool(vdd.get("pending_request"))
        vdd_approving = bool(vdd_approval and vdd_approval.get("state") == "approving")
        # restore_failed sessions must keep the virtual display mounted and the VDD PnP
        # device enabled so migrated windows can be restored on retry (detaching/disabling
        # before windows are restored would lose their original placement).
        vdd_active_sessions = [
            session
            for session in vdd_sessions
            if str(session.get("state") or "") not in {"released"}
        ]
        vdd_needs_display = vdd_pending or vdd_approving or bool(vdd_active_sessions)
        shared_approving = isinstance(shared.get("approval"), dict) and shared["approval"].get("state") == "approving"
        has_shared_activity = (
            bool(shared.get("pending_request"))
            or bool(shared.get("sessions"))
            or vdd_pending
            or bool(vdd_sessions)
            or shared_approving
            or vdd_approving
        )
        if state == "idle" and not has_shared_activity:
            # VDD-only sessions run while the hidden desktop never started (idle).
            # Revoking/releasing the last VDD session must detach the virtual display
            # but keep the monitor window/tray alive for future requests (user exit
            # goes through tray Exit / stop, not an automatic kill).
            if self._vdd_monitor_running:
                self._sync_vdd_display_lifecycle(False)
            return
        if state in {"idle", "stopped", "failed", "stopping"}:
            if not has_shared_activity:
                with self._monitor_lock:
                    self._monitor_sid = None
                # The session is gone and no share/vdd work remains: remove the virtual
                # display and let the monitor exit (tray Exit / stop).
                if self._vdd_monitor_running:
                    self._set_monitor_lifecycle(False)
                    self._terminate_monitor()
                return
            # Real-desktop sharing or VDD retry work can be active while the hidden-desktop
            # session is idle; keep the single monitor window available.
            sid = "shared"
        elif state != "running" or not sid:
            if not has_shared_activity:
                if self._vdd_monitor_running:
                    self._set_monitor_lifecycle(False)
                    self._terminate_monitor()
                return
            sid = "shared"
        with self._monitor_lock:
            proc = self._monitor_proc
            if self._monitor_sid == sid and proc is not None and proc.poll() is None:
                self._sync_vdd_display_lifecycle(vdd_needs_display if vdd_present else True)
                return
            old = proc
            if old is not None and old.poll() is None:
                try:
                    old.terminate()
                except Exception:
                    pass
            self._monitor_sid = str(sid)
            try:
                cmd, flags = self._monitor_launch()
                self._monitor_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags,
                    env=self._monitor_env(),
                    cwd=str(self.settings.runtime_path),
                )
                logger.info("monitor window launched pid=%s", self._monitor_proc.pid)
            except Exception as exc:
                self._monitor_proc = None
                logger.warning("monitor launch failed: %s", exc)
                # No monitor process means no virtual display: undo any attach.
                if self._vdd_monitor_running:
                    self._set_monitor_lifecycle(False)
                return
        # Attach the virtual display only after the monitor process is running.
        if vdd_present:
            self._vdd_monitor_running = True
            try:
                self.session.set_monitor_running(True, attach_display=bool(vdd_needs_display))
            except Exception as exc:  # noqa: BLE001
                logger.warning("VDD attach for monitor failed: %s", exc)
        else:
            self._set_monitor_lifecycle(True)

    def _on_session_event(self, event: str, data: dict[str, Any]) -> None:
        if event == "state":
            try:
                self._ensure_monitor(data)
            except Exception:
                pass
            try:
                self._sync_broker_viewers()
            except Exception as exc:
                logger.warning("sync broker viewers failed: %s", exc)
            self._shared_wake.set()
        if event not in {"state", "action"}:
            return
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast_json(event, data), loop)
        except Exception:
            pass

    def _on_broker_status(self, status: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast_json("state", self._status_payload()), loop)
        except Exception:
            pass

    def _on_broker_frame(self, meta: dict[str, Any], jpeg: bytes) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._dispatch_frame(meta, jpeg), loop)
        except Exception:
            pass

    async def _clients_snapshot(self) -> list[WebSocket]:
        with self._clients_lock:
            return list(self._clients.values())

    async def _broadcast_json(self, event: str, data: dict[str, Any]) -> None:
        clients = await self._clients_snapshot()
        if not clients:
            return
        message = {"type": "state" if event == "state" else "action", "data": data}
        await asyncio.gather(*(self._send_json(ws, message) for ws in clients), return_exceptions=True)

    async def _dispatch_frame(self, meta: dict[str, Any], jpeg: bytes) -> None:
        """Hand a desktop frame to every active desktop viewer; newest frame wins.

        A slow viewer used to stall everyone (frames were broadcast with a single
        ``asyncio.gather``); now every viewer has its own size-1 slot and drain task.
        """
        meta = dict(meta)
        meta.setdefault("source", "desktop")
        with self._clients_lock:
            clients = self._active_desktop_viewers_locked()
        self._queue_viewer_frames(clients, meta, jpeg)

    async def _dispatch_shared_frame(self, meta: dict[str, Any], jpeg: bytes) -> None:
        share_id = str(meta.get("share_id") or "")
        if not share_id:
            return
        route = _frame_route(meta)
        with self._clients_lock:
            clients = [
                (viewer_id, self._clients[viewer_id])
                for viewer_id in self._shared_viewer_ids_locked(share_id, route)
                if viewer_id in self._clients
            ]
        self._queue_viewer_frames(clients, meta, jpeg)

    def _queue_viewer_frames(
        self,
        clients: list[tuple[str, WebSocket]],
        meta: dict[str, Any],
        jpeg: bytes,
    ) -> None:
        for viewer_id, websocket in clients:
            state = self._frame_states.get(viewer_id)
            if state is None or state.get("websocket") is not websocket:
                # A reconnect with the same viewer id must never inherit (or be torn down
                # by) the previous connection's slot.
                state = {"latest": None, "task": None, "websocket": websocket}
                self._frame_states[viewer_id] = state
            state["latest"] = (meta, jpeg)
            task = state.get("task")
            if task is None or task.done():
                state["task"] = asyncio.get_running_loop().create_task(
                    self._drain_client(viewer_id, websocket, state)
                )

    async def _drain_client(self, viewer_id: str, websocket: WebSocket, state: dict[str, Any]) -> None:
        try:
            while True:
                item = state.get("latest")
                if item is None:
                    return
                state["latest"] = None
                current_meta, current_jpeg = item
                source = str(current_meta.get("source") or "desktop")
                frame_message = {
                    "type": "frame_meta",
                    "meta": current_meta,
                    "seq": current_meta.get("seq"),
                    "stale": bool(current_meta.get("stale")),
                    "fullscreen": bool(current_meta.get("fullscreen", source == "desktop")),
                    "source": source,
                    "fps_actual": current_meta.get("fps_actual"),
                    "fps_target": current_meta.get("fps_target"),
                    "sent_at": current_meta.get("sent_at"),
                }
                if source == "shared":
                    frame_message["share_id"] = current_meta.get("share_id")
                try:
                    await websocket.send_json(frame_message)
                    await websocket.send_bytes(current_jpeg)
                except Exception:
                    # Only drop the connection this task actually owns.
                    self._drop_client(viewer_id, websocket)
                    return
        finally:
            if state.get("task") is asyncio.current_task():
                state["task"] = None

    def _drop_client(self, viewer_id: str, websocket: WebSocket | None = None) -> None:
        """Remove a viewer, but only when ``websocket`` is still the registered one."""
        with self._clients_lock:
            current = self._clients.get(viewer_id)
            if websocket is not None and current is not websocket:
                return
            self._clients.pop(viewer_id, None)
        state = self._frame_states.get(viewer_id)
        if state is not None and (websocket is None or state.get("websocket") is websocket):
            state["latest"] = None
            self._frame_states.pop(viewer_id, None)
        with self._clients_lock:
            self._viewer_sources.pop(viewer_id, None)
        self._shared_wake.set()
        if current is not None:
            try:
                asyncio.get_running_loop().create_task(current.close())
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Shared real-window preview: binary frame_meta + JPEG, on demand, paced
    # by the runtime preview FPS cap and the selected resolution box.
    # ------------------------------------------------------------------
    def _shared_preview_loop(self) -> None:
        last_img_hash: dict[str, str] = {}
        last_frame_seq: dict[str, int] = {}
        last_jpeg: dict[str, bytes] = {}
        next_due: dict[str, float] = {}
        fps_times: dict[str, deque[float]] = {}
        while not self._stop_event.is_set():
            self._shared_wake.clear()
            if self._shared_resend:
                self._shared_resend = False
                next_due.clear()
                last_frame_seq.clear()
            try:
                targets, wildcard = self._active_shared_targets()
            except Exception as exc:
                self._log_preview_exception("targets", exc)
                targets = {ROUTE_SHARED: set(), ROUTE_VDD: set()}
                wildcard = {ROUTE_SHARED: False, ROUTE_VDD: False}
            any_subscription = any(targets[r] for r in targets) or any(wildcard.values())
            if not any_subscription:
                if last_img_hash or last_frame_seq or last_jpeg or fps_times or self._shared_latest:
                    last_img_hash.clear()
                    last_frame_seq.clear()
                    last_jpeg.clear()
                    next_due.clear()
                    fps_times.clear()
                    self._shared_latest.clear()
                self._shared_wake.wait(0.2)
                continue
            try:
                records = self._active_route_session_records()
            except Exception as exc:
                self._log_preview_exception("collect", exc)
                records = []
            # Map every active session by its preview key and classify by route so shared
            # and VDD frames/managers never get mixed up (VirtualDesktopSession has no
            # public share_id field on older data classes; _session_share_id handles both).
            active_ids: dict[str, set[str]] = {ROUTE_SHARED: set(), ROUTE_VDD: set()}
            pairs: dict[str, tuple[str, Any, Any]] = {}
            for route, manager, session in records:
                sid = _session_share_id(session)
                if not sid:
                    continue
                active_ids[route].add(sid)
                pairs[sid] = (route, manager, session)
            desired: set[str] = set()
            for route in (ROUTE_SHARED, ROUTE_VDD):
                desired |= active_ids[route] if wildcard[route] else (active_ids[route] & targets[route])
            for key in list(last_img_hash):
                if key not in desired:
                    last_img_hash.pop(key, None)
                    last_frame_seq.pop(key, None)
                    last_jpeg.pop(key, None)
                    next_due.pop(key, None)
                    fps_times.pop(key, None)
                    self._shared_latest.pop(key, None)
            for key in list(last_frame_seq):
                if key not in desired:
                    last_frame_seq.pop(key, None)
            for key in list(last_jpeg):
                if key not in desired:
                    last_jpeg.pop(key, None)
            if not desired:
                self._shared_wake.wait(0.2)
                continue
            try:
                fps_target = float(self.session.preview_fps)
                interval = 1.0 / max(1.0, fps_target)
                resolution = self.session.preview_resolution
                box = PREVIEW_RESOLUTIONS.get(resolution, PREVIEW_RESOLUTIONS["1080p"])
                quality = int(max(30, min(95, self.settings.preview_jpeg_quality)))
            except Exception as exc:
                self._log_preview_exception("config", exc)
                self._shared_wake.wait(0.2)
                continue
            now = time.monotonic()
            for sid in list(desired):
                if self._stop_event.is_set():
                    break
                pair = pairs.get(sid)
                if pair is None:
                    continue
                if now < next_due.get(sid, 0.0):
                    continue
                route, manager, _session = pair
                started = time.monotonic()
                previous_due = next_due.get(sid)
                if previous_due is None or previous_due < started - interval:
                    due = started + interval
                else:
                    due = max(started, previous_due + interval)
                next_due[sid] = due
                try:
                    preview_kwargs: dict[str, Any] = {"max_width": box[0], "max_height": box[1]}
                    known_seq = last_frame_seq.get(sid) if last_jpeg.get(sid) is not None else None
                    if known_seq is not None:
                        preview_kwargs["known_seq"] = known_seq
                    frame = manager.preview_raw(sid, **preview_kwargs)
                except Exception as exc:
                    self._log_preview_exception(sid, exc)
                    continue
                try:
                    meta = dict(frame["meta"])
                    meta.setdefault("source", "shared")
                    meta.setdefault("route", "shared-vdd" if route == ROUTE_VDD else "shared-desktop")
                    meta["share_id"] = str(meta.get("share_id") or sid)
                    frame_seq_raw = frame.get("frame_seq") if isinstance(frame, dict) else None
                    if frame_seq_raw is None and isinstance(frame.get("meta"), dict):
                        frame_seq_raw = frame["meta"].get("frame_seq")
                    frame_seq = int(frame_seq_raw) if frame_seq_raw is not None else None
                    frame_ts = frame.get("frame_timestamp") if isinstance(frame, dict) else None
                    if frame_ts is None and isinstance(frame.get("meta"), dict):
                        frame_ts = frame["meta"].get("frame_timestamp")
                    bgr = frame.get("bgr") if isinstance(frame, dict) else None
                    if frame_seq is not None:
                        # WGC path: frame identity is the capture sequence number, not a frame hash.
                        meta["frame_seq"] = frame_seq
                        if frame_ts is not None:
                            meta["frame_timestamp"] = frame_ts
                        if last_frame_seq.get(sid) == frame_seq and last_jpeg.get(sid) is not None:
                            unchanged = True
                            data = last_jpeg[sid]
                        else:
                            if bgr is None:
                                raise RuntimeError("preview_raw returned no pixels for a new frame")
                            ok, encoded = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                            if not ok:
                                logger.warning("shared preview encode failed sid=%s", sid)
                                continue
                            data = encoded.tobytes()
                            unchanged = False
                            last_frame_seq[sid] = frame_seq
                            last_jpeg[sid] = data
                            last_img_hash.pop(sid, None)
                    else:
                        # Legacy/PrintWindow path (no capture seq): keep the MD5 unchanged check.
                        if bgr is None:
                            raise RuntimeError("preview_raw returned no pixels")
                        img_hash = hashlib.md5(bgr.tobytes(), usedforsecurity=False).hexdigest()
                        unchanged = last_img_hash.get(sid) == img_hash
                        if unchanged:
                            data = last_jpeg.get(sid)
                        else:
                            ok, encoded = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                            if not ok:
                                logger.warning("shared preview encode failed sid=%s", sid)
                                continue
                            data = encoded.tobytes()
                            last_img_hash[sid] = img_hash
                            last_jpeg[sid] = data
                    if not data:
                        continue
                    times = fps_times.setdefault(sid, deque(maxlen=240))
                    ts = time.monotonic()
                    times.append(ts)
                    window = max(0.25, min(2.0, ts - times[0])) if times else 1.0
                    recent = sum(1 for t in times if ts - t <= 2.0)
                    meta["unchanged"] = unchanged
                    meta["fps_target"] = fps_target
                    meta["fps_actual"] = round(recent / window, 2) if window > 0 else 0.0
                    meta["resolution"] = resolution
                    meta["sent_at"] = time.time()
                    meta["frame_ts"] = meta["sent_at"]
                    meta["stale"] = False
                    self._shared_seq[sid] = int(self._shared_seq.get(sid, 0)) + 1
                    meta["seq"] = self._shared_seq[sid]
                    self._shared_latest[sid] = (dict(meta), data)
                    loop = self._loop
                    if loop is not None and loop.is_running():
                        try:
                            asyncio.run_coroutine_threadsafe(self._dispatch_shared_frame(meta, data), loop)
                        except Exception as exc:
                            self._log_preview_exception(f"{sid}:dispatch", exc)
                except Exception as exc:
                    self._log_preview_exception(f"{sid}:frame", exc)
            pending_due = [next_due[sid] for sid in desired if sid in next_due]
            if pending_due:
                timeout = max(0.0, min(0.2, min(pending_due) - time.monotonic()))
            else:
                timeout = 0.2
            _precise_event_wait(self._shared_wake, timeout)

    # ------------------------------------------------------------------
    # Preview input worker (off the event loop)
    # ------------------------------------------------------------------
    def _input_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._input_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            viewer_id, websocket, payload = item
            loop = self._loop
            action = str(payload.get("action") or "input")
            try:
                buttons = int(payload.get("buttons") or 0)
            except Exception:
                buttons = 0
            passive_move = (
                action == "pointer"
                and str(payload.get("event")) == "move"
                and buttons == 0
            )
            if passive_move and self._input_queue.qsize() >= 2:
                # Coalesce hover moves: never let stale mouse-move messages build a
                # multi-second backlog in front of the user's clicks/keyboard input.
                continue
            try:
                result = self.session.preview_input(payload)
                if passive_move:
                    continue
                response = {"type": "input_ack", "ok": True, "viewerId": viewer_id, "action": action, "result": result}
            except Exception as exc:
                if passive_move:
                    continue
                response = {
                    "type": "input_error",
                    "ok": False,
                    "viewerId": viewer_id,
                    "action": action,
                    "code": getattr(exc, "code", "INPUT_ERROR"),
                    "message": str(exc),
                }
            if loop is not None and loop.is_running():
                try:
                    asyncio.run_coroutine_threadsafe(self._send_json(websocket, response), loop)
                except Exception:
                    pass


_preview_server: PreviewServer | None = None
_preview_lock = threading.Lock()


def start_preview_server(session: IsolationSession, settings: Settings) -> PreviewServer | None:
    global _preview_server
    if not settings.preview:
        return None
    with _preview_lock:
        if _preview_server is not None and _preview_server._started:
            return _preview_server
        server = PreviewServer(session, settings)
        server.start()
        _preview_server = server
        return server


def stop_preview_server() -> None:
    global _preview_server
    with _preview_lock:
        server, _preview_server = _preview_server, None
    if server is not None:
        server.stop()
