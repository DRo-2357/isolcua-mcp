"""Loopback-only preview page, on-demand frame stream, control & input API."""

from __future__ import annotations

import asyncio
import base64
import hashlib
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

from windows_mcp_isolated.config import Settings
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
        print(f"[isolcua-mcp] Preview: {self.url}", file=sys.stderr, flush=True)
        logger.info("preview server started on 127.0.0.1:%s (on-demand rendering)", self.port)

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        self._terminate_monitor()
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
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
        action = str((body or {}).get("action") or "").lower()
        payload = body or {}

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
            # User-only shared-window controls. AI cannot approve its own share request.
            "approve_share": _share_action(lambda: self.session.shared.approve_share(payload.get("request_id"))),
            "deny_share": _share_action(lambda: self.session.shared.deny_share(payload.get("request_id"))),
            "revoke_share": _share_action(lambda: self.session.shared.revoke_share(payload.get("share_id") or None)),
            "resume_share": _share_action(lambda: self.session.shared.resume_share(payload.get("share_id") or None)),
        }
        handler = actions.get(action)
        if handler is None:
            return JSONResponse({"ok": False, "error": f"unsupported preview action: {action!r}"}, status_code=400)
        try:
            await asyncio.to_thread(handler)
            return JSONResponse({"ok": True, "status": self._status_payload()})
        except Exception as exc:
            message = str(exc)
            code = getattr(exc, "code", "ERROR")
            return JSONResponse({"ok": False, "error": message, "code": code}, status_code=409)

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
                    self.broker.viewer_update(viewer_id, active)
                    if active:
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
            state = self._frame_states.get(viewer_id)
            if state is not None and state.get("websocket") is websocket:
                state["latest"] = None
                self._frame_states.pop(viewer_id, None)
            # A reconnect reuses the same viewer id: only the connection that is still
            # registered may retire the viewer, otherwise the new connection's pipeline
            # would be stopped (and restarted) while it is still streaming.
            if is_current:
                self.broker.viewer_disconnected(viewer_id)

    async def _send_json(self, websocket: WebSocket, message: dict[str, Any]) -> None:
        try:
            await websocket.send_json(message)
        except Exception:
            pass

    async def _send_latest_frame(self, websocket: WebSocket) -> None:
        """Hand the current newest frame to one viewer (initial picture, not a resend loop)."""
        try:
            latest = self.broker.latest_frame()
        except Exception:
            latest = None
        if latest is None:
            return
        meta, jpeg = latest
        message = {
            "type": "frame_meta",
            "meta": meta,
            "seq": meta.get("seq"),
            "stale": False,
            "fullscreen": True,
            "fps_actual": meta.get("fps_actual"),
            "fps_target": meta.get("fps_target"),
            "sent_at": meta.get("sent_at"),
        }
        try:
            await websocket.send_json(message)
            await websocket.send_bytes(jpeg)
        except Exception:
            pass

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

    def _ensure_monitor(self, status: dict[str, Any]) -> None:
        if not self.settings.monitor:
            return
        state = str(status.get("state") or "")
        sid = status.get("session_id")
        if state in {"idle", "stopped", "failed", "stopping"}:
            with self._monitor_lock:
                self._monitor_sid = None
            return
        if state != "running" or not sid:
            return
        with self._monitor_lock:
            if self._monitor_sid == sid:
                return
            old = self._monitor_proc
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

    def _on_session_event(self, event: str, data: dict[str, Any]) -> None:
        if event == "state":
            try:
                self._ensure_monitor(data)
            except Exception:
                pass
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
        """Hand the frame to every viewer; each viewer keeps only its newest frame.

        A slow viewer used to stall everyone (frames were broadcast with a single
        ``asyncio.gather``); now every viewer has its own size-1 slot and drain task.
        """
        with self._clients_lock:
            clients = list(self._clients.items())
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
                frame_message = {
                    "type": "frame_meta",
                    "meta": current_meta,
                    "seq": current_meta.get("seq"),
                    "stale": bool(current_meta.get("stale")),
                    "fullscreen": bool(current_meta.get("fullscreen", True)),
                    "fps_actual": current_meta.get("fps_actual"),
                    "fps_target": current_meta.get("fps_target"),
                    "sent_at": current_meta.get("sent_at"),
                }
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
        if current is not None:
            try:
                asyncio.get_running_loop().create_task(current.close())
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Shared real-window preview (read-only, on demand; text JSON frames avoid
    # interleaving with the hidden-desktop binary frame stream)
    # ------------------------------------------------------------------
    def _shared_preview_loop(self) -> None:
        last_sig: dict[str, str] = {}
        while not self._stop_event.is_set():
            try:
                try:
                    viewers_active = int((self.broker.status() or {}).get("viewers_active") or 0)
                except Exception:
                    viewers_active = 0
                has_clients = bool(self._clients) and viewers_active > 0
                sessions = self.session.shared.active_sessions() if has_clients else []
            except Exception:
                sessions = []
                has_clients = False
            if not has_clients or not sessions:
                last_sig.clear()
                self._stop_event.wait(0.3)
                continue
            for session in sessions:
                if self._stop_event.is_set():
                    break
                try:
                    frame = self.session.shared.preview_jpeg(
                        session.share_id,
                        max_width=640,
                        quality=self.settings.preview_jpeg_quality,
                    )
                except Exception:
                    last_sig.pop(session.share_id, None)
                    continue
                sig = hashlib.md5(frame["data"], usedforsecurity=False).hexdigest()
                if last_sig.get(session.share_id) == sig:
                    continue
                last_sig[session.share_id] = sig
                loop = self._loop
                if loop is not None and loop.is_running():
                    try:
                        asyncio.run_coroutine_threadsafe(self._broadcast_shared_frame(frame["meta"], frame["data"]), loop)
                    except Exception:
                        pass
            self._stop_event.wait(0.4)

    async def _broadcast_shared_frame(self, meta: dict[str, Any], jpeg: bytes) -> None:
        clients = await self._clients_snapshot()
        if not clients:
            return
        message = {
            "type": "shared_frame",
            "meta": meta,
            "jpeg": base64.b64encode(jpeg).decode("ascii"),
        }
        await asyncio.gather(*(self._send_json(ws, message) for ws in clients), return_exceptions=True)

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
