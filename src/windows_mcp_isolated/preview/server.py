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

logger = logging.getLogger("wmis.preview")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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
        self.broker.add_frame_listener(self._on_broker_frame)
        self.broker.add_status_listener(self._on_broker_status)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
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
            self.session.display_lifecycle.reconcile_startup()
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
        return status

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

        def _share_action(fn: Any) -> Any:
            def _run() -> Any:
                result = fn()
                self.session.notify_state()
                return result
            return _run

        actions = {
            "pause": self.session.pause,
            "resume": self.session.resume,
            "stop": self.session.stop,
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
            "revoke_vdd": _share_action(
                lambda: self.session.virtual_desktop.revoke(payload.get("session_id") or payload.get("share_id") or None)
            ),
            "resume_vdd": _share_action(
                lambda: self.session.virtual_desktop.resume_session(payload.get("session_id") or payload.get("share_id") or None)
            ),
            "request_vdd": _share_action(
                lambda: self.session.virtual_desktop.request_virtual_desktop(
                    scope=str(payload.get("scope") or "observe"),
                    reason=str(payload.get("reason") or ""),
                    window_id=(str(payload.get("window_id")) if payload.get("window_id") else None),
                )
            ),
            "attach_vdd_window": _share_action(
                lambda: self.session.virtual_desktop.request_attach(
                    str(payload.get("window_id") or ""),
                    scope=str(payload.get("scope") or "observe"),
                    reason=str(payload.get("reason") or ""),
                )
            ),
            "detach_vdd_window": _share_action(
                lambda: self.session.virtual_desktop.detach_window(
                    str(payload.get("window_id") or ""),
                    session_id=(str(payload.get("session_id")) if payload.get("session_id") else None),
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
            response: dict[str, Any] = {"ok": True, "status": self._status_payload()}
            if result is not None:
                response["result"] = result
            return JSONResponse(response)
        except Exception as exc:
            message = str(exc)
            code = getattr(exc, "code", "ERROR")
            logger.warning(
                "control action=%s received=%.3f finished=%.3f latency_ms=%.1f ok=False code=%s error=%s",
                action,
                received_at,
                time.time(),
                (time.perf_counter() - started_perf) * 1000.0,
                code,
                message,
            )
            return JSONResponse({"ok": False, "error": message, "code": code}, status_code=409)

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
            self._viewer_sources[viewer_id] = {"source": "desktop", "share_id": None, "active": False}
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
                    source = str(message.get("source") or "desktop").strip().lower()
                    share_id_raw = message.get("share_id")
                    share_id = str(share_id_raw) if share_id_raw else None
                    self._apply_viewer_subscription(viewer_id, active, source, share_id)
                    if active and source != "shared":
                        # Frames are never reused, so a viewer that becomes visible must
                        # be handed the current picture instead of waiting for the next
                        # render (which may never come if the desktop is idle or stalled).
                        await self._send_latest_frame(websocket)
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

    def _apply_viewer_subscription(self, viewer_id: str, active: bool, source: str, share_id: str | None) -> None:
        source = "shared" if source == "shared" else "desktop"
        share_id = share_id if source == "shared" and share_id else None
        with self._clients_lock:
            self._viewer_sources[viewer_id] = {"source": source, "share_id": share_id, "active": bool(active)}
        # Desktop capture runs only while a visible viewer is subscribed to it.
        self.broker.viewer_update(viewer_id, bool(active) and source == "desktop")
        if source != "desktop":
            state = self._frame_states.get(viewer_id)
            if state is not None:
                state["latest"] = None
        # A new shared subscription must receive the current picture even if the window
        # itself has not changed since the previous capture.
        self._shared_resend = True
        self._shared_wake.set()

    def _active_desktop_viewers_locked(self) -> list[tuple[str, WebSocket]]:
        return [
            (viewer_id, ws)
            for viewer_id, ws in self._clients.items()
            if (self._viewer_sources.get(viewer_id) or {}).get("active")
            and (self._viewer_sources.get(viewer_id) or {}).get("source") == "desktop"
        ]

    def _active_shared_targets(self) -> tuple[set[str], bool]:
        with self._clients_lock:
            targets: set[str] = set()
            wildcard = False
            for viewer_id, sub in self._viewer_sources.items():
                if not sub.get("active") or sub.get("source") != "shared":
                    continue
                if viewer_id not in self._clients:
                    continue
                share_id = sub.get("share_id")
                if share_id:
                    targets.add(str(share_id))
                else:
                    wildcard = True
            return targets, wildcard

    def _shared_viewer_ids_locked(self, share_id: str) -> list[str]:
        ids: list[str] = []
        for viewer_id, sub in self._viewer_sources.items():
            if viewer_id not in self._clients:
                continue
            if not sub.get("active") or sub.get("source") != "shared":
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
            self._vdd_monitor_running = False
            try:
                self.session.on_monitor_exited()
            except Exception as exc:  # noqa: BLE001
                logger.warning("VDD detach on monitor exit failed: %s", exc)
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

    def _ensure_monitor(self, status: dict[str, Any]) -> None:
        if not self.settings.monitor:
            return
        state = str(status.get("state") or "")
        sid = status.get("session_id")
        shared = status.get("shared") or {}
        vdd = status.get("virtual_desktop") or {}
        has_shared_activity = (
            bool(shared.get("pending_request"))
            or bool(shared.get("sessions"))
            or bool(vdd.get("pending_request"))
            or bool(vdd.get("sessions"))
            or (isinstance(shared.get("approval"), dict) and shared["approval"].get("state") == "approving")
            or (isinstance(vdd.get("approval"), dict) and vdd["approval"].get("state") == "approving")
        )
        if state in {"idle", "stopped", "failed", "stopping"}:
            if not has_shared_activity:
                with self._monitor_lock:
                    self._monitor_sid = None
                # The session is gone and no share/vdd work remains: remove the virtual
                # display and let the monitor exit (tray Exit / stop / idle).
                if self._vdd_monitor_running:
                    self._set_monitor_lifecycle(False)
                    self._terminate_monitor()
                return
            # Real-desktop sharing can be active while the hidden-desktop session is idle;
            # keep the single monitor window available so the user can see/approve it.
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
                if not self._vdd_monitor_running:
                    self._set_monitor_lifecycle(True)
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
        self._set_monitor_lifecycle(True)

    def _on_session_event(self, event: str, data: dict[str, Any]) -> None:
        if event == "state":
            try:
                self._ensure_monitor(data)
            except Exception:
                pass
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
        with self._clients_lock:
            clients = [
                (viewer_id, self._clients[viewer_id])
                for viewer_id in self._shared_viewer_ids_locked(share_id)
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
        last_jpeg: dict[str, bytes] = {}
        next_due: dict[str, float] = {}
        fps_times: dict[str, deque[float]] = {}
        while not self._stop_event.is_set():
            self._shared_wake.clear()
            if self._shared_resend:
                self._shared_resend = False
                next_due.clear()
            managers: dict[str, Any] = {}
            try:
                targets, wildcard = self._active_shared_targets()
                if targets or wildcard:
                    pairs = [(self.session.shared, s) for s in self.session.shared.active_sessions()]
                    pairs += [(self.session.virtual_desktop, s) for s in self.session.virtual_desktop.active_sessions()]
                    sessions = [s for _, s in pairs]
                    managers = {s.share_id: mgr for mgr, s in pairs}
                else:
                    sessions = []
            except Exception:
                targets, wildcard, sessions = set(), False, []
            if not sessions:
                last_img_hash.clear()
                last_jpeg.clear()
                next_due.clear()
                fps_times.clear()
                self._shared_latest.clear()
                self._shared_wake.wait(0.2)
                continue
            active_ids = {s.share_id for s in sessions}
            desired = active_ids if wildcard else (active_ids & targets)
            for key in list(last_img_hash):
                if key not in desired:
                    last_img_hash.pop(key, None)
                    last_jpeg.pop(key, None)
                    next_due.pop(key, None)
                    fps_times.pop(key, None)
                    self._shared_latest.pop(key, None)
            if not desired:
                self._shared_wake.wait(0.2)
                continue
            fps_target = float(self.session.preview_fps)
            interval = 1.0 / max(1.0, fps_target)
            resolution = self.session.preview_resolution
            box = PREVIEW_RESOLUTIONS.get(resolution, PREVIEW_RESOLUTIONS["1080p"])
            quality = int(max(30, min(95, self.settings.preview_jpeg_quality)))
            now = time.monotonic()
            for session in sessions:
                sid = session.share_id
                if sid not in desired or self._stop_event.is_set():
                    continue
                if now < next_due.get(sid, 0.0):
                    continue
                started = time.monotonic()
                next_due[sid] = started + interval
                try:
                    manager = managers.get(sid)
                    if manager is None:
                        continue
                    frame = manager.preview_raw(
                        sid,
                        max_width=box[0],
                        max_height=box[1],
                    )
                except Exception:
                    continue
                meta = dict(frame["meta"])
                bgr = frame["bgr"]
                img_hash = hashlib.md5(bgr.tobytes(), usedforsecurity=False).hexdigest()
                unchanged = last_img_hash.get(sid) == img_hash
                if unchanged:
                    data = last_jpeg.get(sid)
                else:
                    ok, encoded = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                    if not ok:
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
                    except Exception:
                        pass
            pending_due = [next_due[sid] for sid in desired if sid in next_due]
            timeout = 0.2
            if pending_due:
                timeout = max(0.002, min(0.2, min(pending_due) - time.monotonic()))
            self._shared_wake.wait(timeout)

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
