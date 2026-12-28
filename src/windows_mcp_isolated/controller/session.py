"""Central isolation session: lifecycle, gate, worker RPC, action history."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from windows_mcp_isolated import UPSTREAM_BASELINE, __version__
from windows_mcp_isolated.config import DEFAULT_PREVIEW_RESOLUTION, PREVIEW_FPS_CAPS, PREVIEW_RESOLUTIONS, Settings
from windows_mcp_isolated.controller.display_lifecycle import VddTopologyController
from windows_mcp_isolated.controller.gate import Gate
from windows_mcp_isolated.controller.shared_desktop import SharedDesktopManager
from windows_mcp_isolated.controller.snapshot_cache import SnapshotCache
from windows_mcp_isolated.controller.virtual_desktop_manager import VirtualDesktopManager
from windows_mcp_isolated.controller.worker_manager import WorkerHandle, WorkerManager
from windows_mcp_isolated.errors import (
    ISOLATION_BUSY,
    ISOLATION_NOT_STARTED,
    ISOLATION_PAUSED,
    ISOLATION_STOPPED,
    ISOLATION_TAKEOVER_REQUIRED,
    ISOLATION_USER_TAKEOVER,
    CONTROL_PENDING,
    CONTROL_REQUEST_NOT_FOUND,
    CONTROL_REQUIRED,
    INVALID_ARGUMENT,
    VDD_UNAVAILABLE,
    WORKER_CRASHED,
    WMISError,
)
from windows_mcp_isolated.models import SessionState

Listener = Callable[[str, dict[str, Any]], None]
logger = logging.getLogger("wmis.controller")


class IsolationSession:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings.from_env()
        self.gate = Gate()
        self.snapshot_cache = SnapshotCache()
        # Shared real-desktop windows (user-owned; AI borrows in the background). Runs in
        # this controller process on the default desktop; independent of the hidden worker.
        self.shared = SharedDesktopManager(self.settings, on_event=self._shared_event)
        # Route 3 virtual-desktop (VDD) permissions are managed separately from Route 2
        # window-level shares; both report through the same monitor/status stream.
        self.virtual_desktop = VirtualDesktopManager(self.settings, on_event=self._shared_event)
        # On-demand VDD topology lifecycle (attach while the monitor runs, detach on exit).
        self.display_lifecycle = VddTopologyController(self.settings)
        self._monitor_running = False
        self._monitor_visible = True
        self._last_vdd_release: dict[str, Any] | None = None
        self._manager = WorkerManager(self.settings)
        self._worker: WorkerHandle | None = None
        self._lifecycle_lock = threading.RLock()
        self._rpc_lock = threading.Lock()
        self._listeners_lock = threading.RLock()
        self._listeners: list[Listener] = []
        self._actions: deque[dict[str, Any]] = deque(maxlen=50)
        self._last_error: dict[str, Any] | None = None
        self._started_at: float | None = None
        self._last_activity: float | None = None
        self._latest_frame: dict[str, Any] | None = None
        self._preview_info: dict[str, Any] = {"ready": False, "port": None, "url_file": None}
        self._preview_resolution = (
            self.settings.preview_resolution
            if self.settings.preview_resolution in PREVIEW_RESOLUTIONS
            else DEFAULT_PREVIEW_RESOLUTION
        )
        self._preview_fps = float(self.settings.preview_fps)
        self._preview_runtime: dict[str, Any] = {
            "resolution": self._preview_resolution,
            "rendering": False,
            "viewers_active": 0,
            "viewers_total": 0,
            "fps_target": self._preview_fps,
            "fps_min": self.settings.preview_min_fps,
            "fps_actual": 0.0,
            "frame_seq": 0,
            "has_frame": False,
            "stale": False,
            "last_frame_at": None,
            "last_error": None,
        }
        self._preview_last_error: dict[str, Any] | None = None
        self._preview_input_lock = threading.RLock()
        # Control authority is independent from session state: the user owns control by
        # default; AI must request it. A consent request auto-grants when its countdown ends
        # unless denied or the user is actively using the desktop. Once granted, AI keeps
        # control until the user takes it back (Windows-MCP consent model, no time limit).
        self._control_owner = "user"
        self._control_request: dict[str, Any] | None = None
        self._control_end_reason: str | None = None
        self._control_timer: threading.Timer | None = None
        self._request_counter = 0

    # ------------------------------------------------------------------
    # Listeners / events
    # ------------------------------------------------------------------
    def add_listener(self, listener: Listener) -> None:
        with self._listeners_lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Listener) -> None:
        with self._listeners_lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event, data)
            except Exception:
                pass

    def _emit_state(self) -> None:
        self._emit("state", self.status())

    def set_preview_info(self, *, ready: bool, port: int | None = None, url_file: str | None = None) -> None:
        self._preview_info = {"ready": ready, "port": port, "url_file": url_file}
        self._emit("state", self.status())

    def set_latest_frame(self, meta: dict[str, Any], data: bytes, *, stale: bool = False) -> None:
        self._latest_frame = {
            "meta": dict(meta),
            "data": data,
            "stale": stale,
            "updated_at": time.time(),
        }
        self._emit("frame", {"meta": meta, "stale": stale})

    def get_latest_frame(self) -> dict[str, Any] | None:
        return self._latest_frame

    def mark_latest_frame_stale(self) -> None:
        with self._lifecycle_lock:
            latest = self._latest_frame
            if latest is None or latest.get("stale"):
                return
            latest["stale"] = True
            meta = dict(latest.get("meta") or {})
        self._emit("frame", {"meta": meta, "stale": True})

    def get_actions(self) -> list[dict[str, Any]]:
        return list(self._actions)

    def set_preview_runtime(self, **fields: Any) -> None:
        with self._lifecycle_lock:
            self._preview_runtime.update(fields)

    @property
    def control_owner(self) -> str:
        with self._lifecycle_lock:
            self._refresh_control_locked()
            return self._control_owner

    @property
    def takeover_active(self) -> bool:
        with self._lifecycle_lock:
            self._refresh_control_locked()
            return self._control_owner == "user"

    @property
    def preview_resolution(self) -> str:
        with self._lifecycle_lock:
            return self._preview_resolution

    @property
    def preview_fps(self) -> float:
        with self._lifecycle_lock:
            return float(self._preview_fps)

    def _shared_event(self, kind: str, payload: dict[str, Any]) -> None:
        if kind == "auto_approve":
            ok = bool(payload.get("ok"))
            self.record_action(
                "Share:auto_approve",
                f"window_id={payload.get('window_id')!r}, scope={payload.get('scope')!r}",
                ok=ok,
                duration_ms=0.0,
                result_summary=str(payload.get("result_summary") or ""),
            )
        elif kind == "approval":
            manager = str(payload.get("manager") or "shared")
            tool = "VirtualDesktop:approve" if manager == "virtual_desktop" else "Share:approve"
            stages = payload.get("stages") or {}
            self.record_action(
                tool,
                f"source={payload.get('source')!r}, request_id={payload.get('request_id')!r}",
                ok=bool(payload.get("ok")),
                duration_ms=float(payload.get("duration_ms") or 0.0),
                result_summary=f"{payload.get('result_summary') or ''} stages={stages}".strip(),
            )
        elif kind == "vdd_attach":
            self.record_action(
                "VirtualDesktop:attach",
                f"session_id={payload.get('session_id')!r}, window_id={payload.get('window_id')!r}, hwnd={payload.get('hwnd')!r}",
                ok=True,
                duration_ms=float(payload.get("duration_ms") or 0.0),
                result_summary=f"{payload.get('result_summary') or ''} stages={payload.get('stages') or {}}",
            )
        elif kind == "vdd_auto_approve":
            ok = bool(payload.get("ok"))
            self.record_action(
                "VirtualDesktop:auto_approve",
                f"request_id={payload.get('request_id')!r}, scope={payload.get('scope')!r}",
                ok=ok,
                duration_ms=float(payload.get("duration_ms") or 0.0),
                result_summary=str(payload.get("result_summary") or ""),
            )
        elif kind == "vdd_detach_window":
            self.record_action(
                "VirtualDesktop:detach_window",
                f"session_id={payload.get('session_id')!r}, window_id={payload.get('window_id')!r}, "
                f"hwnd={payload.get('hwnd')!r}, source={payload.get('source')!r}",
                ok=bool(payload.get("ok", True)),
                duration_ms=float(payload.get("duration_ms") or 0.0),
                result_summary=str(payload.get("result_summary") or ""),
            )
        self._emit_state()

    # ------------------------------------------------------------------
    # Control ownership + AI lease
    # ------------------------------------------------------------------
    def _cancel_control_timer_locked(self) -> None:
        timer, self._control_timer = self._control_timer, None
        if timer is not None:
            timer.cancel()

    def _reset_control_locked(self) -> None:
        self._cancel_control_timer_locked()
        self._control_owner = "user"
        self._control_request = None
        self._control_end_reason = None

    def _refresh_control_locked(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else float(now)
        request = self._control_request
        if request is None or now < float(request["expires_mono"]):
            return False
        self._control_request = None
        if self._control_owner != "user":
            return True
        if request.get("user_active"):
            # The user was operating the desktop during the countdown: stay in control.
            self._control_end_reason = "request_expired_user_active"
        else:
            # Default after the countdown: hand control to the AI (Windows-MCP consent).
            self._control_owner = "ai"
            self._control_end_reason = "request_timeout_grant"
        return True

    def _schedule_control_timer_locked(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else float(now)
        self._cancel_control_timer_locked()
        if self._control_request is None:
            return
        deadline = float(self._control_request["expires_mono"])
        timer = threading.Timer(max(0.005, deadline - now), self._on_control_timer)
        timer.daemon = True
        self._control_timer = timer
        timer.start()

    def _on_control_timer(self) -> None:
        auto_granted = False
        with self._lifecycle_lock:
            self._control_timer = None
            was_pending = self._control_request
            now = time.monotonic()
            self._refresh_control_locked(now)
            if was_pending is not None and self._control_request is None:
                auto_granted = self._control_owner == "ai"
            self._schedule_control_timer_locked(now)
        if auto_granted:
            self.record_action(
                "Control:auto_approve",
                "consent countdown ended without denial or user desktop input",
                ok=True,
                duration_ms=0.0,
                result_summary="ai control granted",
            )
        # Always broadcast at the deadline: status() may have refreshed it a moment earlier.
        self._emit_state()

    def _control_status_locked(self) -> dict[str, Any]:
        now = time.monotonic()
        self._refresh_control_locked(now)
        pending = None
        request = self._control_request
        if request is not None:
            request_remaining = max(0.0, float(request["expires_mono"]) - now)
            pending = {
                "id": int(request["id"]),
                "reason": str(request.get("reason") or ""),
                "requested_at": float(request["requested_at"]),
                "remaining_seconds": round(request_remaining, 3),
                "expires_at": round(time.time() + request_remaining, 3),
                "auto_approve": not bool(request.get("user_active")),
            }
        return {
            "owner": self._control_owner,
            "state": "pending" if pending is not None and self._control_owner != "ai" else self._control_owner,
            "pending_request": pending,
            "last_end_reason": self._control_end_reason,
        }

    def _require_ai_control_locked(self) -> None:
        now = time.monotonic()
        self._refresh_control_locked(now)
        if self._control_owner == "ai":
            return
        if self._control_request is not None:
            raise WMISError(
                CONTROL_PENDING,
                "AI control request is waiting for user approval (or the consent countdown).",
                hint="Wait for the user to approve in the monitor window or for the countdown to finish, then retry.",
            )
        raise WMISError(
            CONTROL_REQUIRED,
            "The user holds control of the hidden desktop; AI operations are disabled.",
            hint="Call IsolationControl(action='request_control', reason='...') and wait for approval or the consent countdown.",
        )

    def request_control(self, reason: str = "") -> dict[str, Any]:
        """Ask the user to let the AI take control. Approval is immediate or after countdown."""
        with self._lifecycle_lock:
            state = self.gate.state
            if state not in (SessionState.RUNNING, SessionState.PAUSED):
                raise WMISError(
                    ISOLATION_NOT_STARTED if state in (SessionState.IDLE, SessionState.STARTING) else ISOLATION_STOPPED,
                    f"Cannot request control while state={state.value}.",
                )
            now = time.monotonic()
            self._refresh_control_locked(now)
            if self._control_owner == "ai" or self._control_request is not None:
                return self.status()
            self._request_counter += 1
            countdown = float(self.settings.control_consent_countdown_seconds)
            self._control_request = {
                "id": self._request_counter,
                "reason": str(reason or "").strip()[:200],
                "requested_at": time.time(),
                "expires_mono": now + countdown,
                "user_active": False,
            }
            self._control_end_reason = None
            self._schedule_control_timer_locked(now)
        self._emit_state()
        return self.status()

    def approve_control(self, request_id: int | None = None) -> dict[str, Any]:
        """User-only: approve the pending AI request immediately."""
        with self._lifecycle_lock:
            state = self.gate.state
            if state not in (SessionState.RUNNING, SessionState.PAUSED):
                raise WMISError(ISOLATION_NOT_STARTED if state in (SessionState.IDLE, SessionState.STARTING) else ISOLATION_STOPPED, f"Cannot approve control while state={state.value}.")
            now = time.monotonic()
            self._refresh_control_locked(now)
            if self._control_owner == "ai":
                return self.status()
            request = self._control_request
            if request is None or (request_id is not None and int(request_id) != int(request["id"])):
                raise WMISError(CONTROL_REQUEST_NOT_FOUND, "No matching pending AI control request.")
            self._control_request = None
            self._control_owner = "ai"
            self._control_end_reason = None
            self._cancel_control_timer_locked()
            reason = str(request.get("reason") or "")
        self.record_action("Control:approve", f"reason={reason!r}", ok=True, duration_ms=0.0, result_summary="ai control granted")
        self._emit_state()
        return self.status()

    def deny_control(self, request_id: int | None = None) -> dict[str, Any]:
        """User-only: reject the pending AI control request."""
        with self._lifecycle_lock:
            now = time.monotonic()
            self._refresh_control_locked(now)
            request = self._control_request
            if request is None or (request_id is not None and int(request_id) != int(request["id"])):
                raise WMISError(CONTROL_REQUEST_NOT_FOUND, "No matching pending AI control request.")
            self._control_request = None
            self._control_end_reason = "request_denied"
            self._cancel_control_timer_locked()
            reason = str(request.get("reason") or "")
        self.record_action("Control:deny", f"reason={reason!r}", ok=True, duration_ms=0.0, result_summary="request denied")
        self._emit_state()
        return self.status()

    def set_preview_resolution(self, resolution: str) -> dict[str, Any]:
        name = str(resolution or "").strip().lower()
        if name not in PREVIEW_RESOLUTIONS:
            raise WMISError(INVALID_ARGUMENT, f"Unsupported preview resolution {resolution!r}; choose one of {sorted(PREVIEW_RESOLUTIONS)}.")
        changed = False
        with self._lifecycle_lock:
            if name != self._preview_resolution:
                self._preview_resolution = name
                self._preview_runtime["resolution"] = name
                changed = True
        if changed:
            self.record_action("Preview:resolution", f"resolution={name}", ok=True, duration_ms=0.0, result_summary=name)
            self._configure_preview()
            self._emit_state()
        return self.status()

    def set_preview_fps(self, fps: Any) -> dict[str, Any]:
        """Runtime target-FPS cap chosen from the monitor UI presets (30 / 10 / 5)."""
        try:
            value = float(fps)
        except (TypeError, ValueError):
            value = -1.0
        if value not in {float(cap) for cap in PREVIEW_FPS_CAPS}:
            raise WMISError(
                INVALID_ARGUMENT,
                f"Unsupported preview FPS cap {fps!r}; choose one of {list(PREVIEW_FPS_CAPS)}.",
            )
        changed = False
        with self._lifecycle_lock:
            if value != float(self._preview_fps):
                self._preview_fps = value
                self._preview_runtime["fps_target"] = value
                changed = True
        if changed:
            self.record_action("Preview:fps", f"fps={int(value)}", ok=True, duration_ms=0.0, result_summary=f"{int(value)} fps cap")
            self._configure_preview()
            for attr in ("shared", "virtual_desktop"):
                manager = getattr(self, attr, None)
                sync = getattr(manager, "set_preview_fps", None)
                if not callable(sync):
                    continue
                try:
                    sync(value)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Preview:fps manager=%s sync failed: %s", attr, exc)
            self._emit_state()
        return self.status()

    def _configure_preview(self) -> None:
        """Push the current preview geometry/quality/fps to the worker (best effort)."""
        try:
            worker = self._preview_worker()
        except WMISError:
            return
        width, height = self._preview_box_locked()
        try:
            worker.rpc.request(
                "preview.configure",
                {
                    "max_width": width,
                    "max_height": height,
                    "quality": self.settings.preview_jpeg_quality,
                    "fps": float(self._preview_fps),
                },
                timeout=2.0,
                mutating=False,
            )
        except Exception:
            pass

    def _preview_box_locked(self) -> tuple[int, int]:
        width, height = PREVIEW_RESOLUTIONS[self._preview_resolution]
        if self.settings.preview_max_width > 0:
            width = min(width, int(self.settings.preview_max_width))
        return int(width), int(height)

    def record_action(
        self,
        tool: str,
        params_summary: str,
        *,
        ok: bool,
        duration_ms: float,
        result_summary: str = "",
    ) -> None:
        action = {
            "time": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "tool": tool,
            "params": params_summary[:300],
            "ok": bool(ok),
            "duration_ms": round(float(duration_ms), 1),
            "result": result_summary[:300],
        }
        self._actions.append(action)
        self._last_activity = time.monotonic()
        self._emit("action", action)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            worker = self._worker
            state = self.gate.state
            preview = dict(self._preview_info)
            preview.update(getattr(self, "_preview_runtime", {}))
            latest = self._latest_frame
            control = self._control_status_locked()
            owner = control["owner"]
        shared_status = self.shared.status_snapshot()
        vd_status = self.virtual_desktop.status_snapshot()
        try:
            lifecycle = self.display_lifecycle.status()
        except Exception as exc:  # noqa: BLE001
            lifecycle = {"attached": False, "lifecycle_mode": self.settings.vdd_lifecycle, "last_error": str(exc)}
        vd_status["lifecycle"] = lifecycle
        if self._last_vdd_release is not None:
            vd_status["last_release"] = self._last_vdd_release
        if isinstance(vd_status.get("vdd"), dict):
            vd_status["vdd"] = {
                **vd_status["vdd"],
                "attached": lifecycle.get("attached"),
                "attach_supported": lifecycle.get("supported"),
                "detach_supported": lifecycle.get("detached_supported"),
                "lifecycle_mode": lifecycle.get("lifecycle_mode"),
                "last_error": lifecycle.get("last_error"),
                "topology_snapshot": lifecycle.get("topology_snapshot"),
                "device_gate": lifecycle.get("device_gate"),
            }
        return {
            "server": "isolcua",
            "version": __version__,
            "stage": "mvp",
            "state": state.value,
            "control_owner": owner,
            "takeover_active": owner == "user",
            "control": control,
            "worker_pid": worker.pid if worker else None,
            "desktop_name": worker.desktop_name if worker else None,
            "session_id": worker.session_id if worker else None,
            "desktop_ok": bool(worker.hello.get("desktop_ok")) if worker else False,
            "preview": preview,
            "shared": shared_status,
            "virtual_desktop": vd_status,
            "vdd": lifecycle,
            "last_error": self._last_error,
            "snapshot_epoch": self.snapshot_cache.epoch,
            "actions_count": len(self._actions),
            "has_frame": latest is not None,
            "upstream_baseline": UPSTREAM_BASELINE,
            "upstream_body_modified": False,
            "runtime_ready": True,
            "capabilities": {
                "hidden_desktop": True,
                "printwindow_capture": True,
                "uia": True,
                "preview": True,
                "preview_on_demand": True,
                "preview_fullscreen": True,
                "preview_takeover_input": True,
                "windows_mcp_tool_facade": True,
                "private_clipboard": True,
                "browser_cdp": self.settings.browser_cdp != "off",
                "single_source_render": True,
                "shared_windows": True,
                "virtual_desktop": True,
            },
            "settings": {
                "preview": self.settings.preview,
                "preview_fps": float(self._preview_fps),
                "preview_fps_caps": list(PREVIEW_FPS_CAPS),
                "preview_min_fps": self.settings.preview_min_fps,
                "preview_resolution": self._preview_resolution,
                "preview_max_width": self.settings.preview_max_width,
                "preview_jpeg_quality": self.settings.preview_jpeg_quality,
                "preview_resolutions": {name: list(box) for name, box in PREVIEW_RESOLUTIONS.items()},
                "control_consent_countdown_seconds": self.settings.control_consent_countdown_seconds,
                "shared_consent_countdown_seconds": self.settings.shared_consent_countdown_seconds,
                "screenshot_scale": self.settings.screenshot_scale,
                "max_image_size": list(self.settings.max_image_size),
                "browser_cdp": self.settings.browser_cdp,
                "shared_yield_idle_ms": self.settings.shared_yield_idle_ms,
                "vdd_mode": self.settings.vdd_mode,
                "vdd_lifecycle": self.settings.vdd_lifecycle,
                "vdd_device_gate": self.settings.vdd_device_gate,
                "vdd_device_enable_timeout": self.settings.vdd_device_enable_timeout,
                "vdd_device_require_child": self.settings.vdd_device_require_child,
            },
        }

    def notify_state(self) -> None:
        """Broadcast the current status (used after shared-window state changes)."""
        self._emit_state()

    # ------------------------------------------------------------------
    # VDD on-demand lifecycle (only mounted while the monitor runs)
    # ------------------------------------------------------------------
    def _vdd_has_work(self) -> bool:
        """True when a VDD request/session (including restore_failed) still needs the display."""
        manager = self.virtual_desktop
        fn = getattr(manager, "has_unreleased_work", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                pass
        try:
            with manager._lock:  # type: ignore[attr-defined]
                if getattr(manager, "_pending", None) is not None:
                    return True
                approvals = getattr(manager, "_approvals_active", {}) or {}
                if any(a.get("state") == "approving" for a in approvals.values()):
                    return True
                return bool(getattr(manager, "_sessions", None))
        except Exception:
            return False

    def _detach_vdd_if_idle(self) -> dict[str, Any]:
        """Detach the VDD topology and disable the device only when no VDD work remains."""
        lifecycle = self.display_lifecycle
        if not lifecycle.managed:
            return lifecycle.status()
        if self._vdd_has_work():
            return lifecycle.status()
        try:
            return lifecycle.ensure_state(False, self._monitor_visible)
        except Exception as exc:  # noqa: BLE001
            lifecycle._last_error = str(exc)
            return lifecycle.status()

    def set_monitor_running(self, running: bool, visible: bool | None = None, *, attach_display: bool = True) -> dict[str, Any]:
        self._monitor_running = bool(running)
        if visible is not None:
            self._monitor_visible = bool(visible)
        if not attach_display:
            return self.sync_virtual_desktop_display(False)
        lifecycle = self.display_lifecycle
        if not self._monitor_running and self._vdd_has_work():
            # restore_failed / pending work keeps the virtual display mounted and the device enabled.
            return lifecycle.status()
        try:
            return lifecycle.ensure_state(self._monitor_running, self._monitor_visible)
        except Exception as exc:  # noqa: BLE001
            lifecycle._last_error = str(exc)
            return lifecycle.status()

    def sync_virtual_desktop_display(self, needed: bool) -> dict[str, Any]:
        """Attach/detach the VDD according to whether any VDD work needs the display.

        Detaching the virtual display is decoupled from the monitor process lifetime:
        the monitor stays available for Route 1/Route 2 while the VDD is detached as
        soon as no VDD request/approval/active session remains.  Unreleased/restore_failed
        sessions always veto detach/disable so migrated windows can be retried.
        """
        lifecycle = self.display_lifecycle
        if not lifecycle.managed:
            return lifecycle.status()
        if not needed and self._vdd_has_work():
            return lifecycle.status()
        try:
            want = bool(needed) and bool(self._monitor_running)
            return lifecycle.ensure_state(want, self._monitor_visible)
        except Exception as exc:  # noqa: BLE001
            lifecycle._last_error = str(exc)
            return lifecycle.status()

    def set_monitor_visible(self, visible: bool) -> dict[str, Any]:
        self._monitor_visible = bool(visible)
        if not self.display_lifecycle.managed:
            return self.display_lifecycle.status()
        try:
            return self.display_lifecycle.ensure_state(self._monitor_running, self._monitor_visible)
        except Exception as exc:  # noqa: BLE001
            self.display_lifecycle._last_error = str(exc)
            return self.display_lifecycle.status()

    def on_monitor_exited(self) -> dict[str, Any]:
        """Monitor process exited unexpectedly/stopped: restore migrated windows, then detach VDD.

        If restoring migrated windows fails (restore_failed), the virtual display and VDD
        PnP device are left attached/enabled so the session stays retryable; detaching or
        disabling the device before windows are restored would lose their original layout.
        """
        report: dict[str, Any] | None = None
        try:
            report = self.virtual_desktop.release_all()
        except Exception as exc:  # noqa: BLE001
            report = {"ok": False, "failed_sessions": [], "error": str(exc)}
        if isinstance(report, dict):
            self._last_vdd_release = report
        release_ok = True if report is None else bool(isinstance(report, dict) and report.get("ok"))
        self._monitor_running = False
        if not release_ok:
            try:
                status = dict(self.display_lifecycle.status())
            except Exception as exc:  # noqa: BLE001
                status = {"attached": False, "last_error": str(exc)}
            status["restore_failed"] = True
            status["last_release"] = report
            return status
        return self.set_monitor_running(False)

    def prepare_virtual_desktop(self) -> dict[str, Any]:
        """Attach the VDD before a VirtualDesktop request when the monitor lifecycle manages it."""
        lifecycle = self.display_lifecycle
        if not lifecycle.managed:
            return lifecycle.status()
        res = lifecycle.attach()
        if not res.get("ok"):
            gate_action = res.get("device_action") if isinstance(res.get("device_action"), dict) else {}
            gate_status = res.get("device_gate") if isinstance(res.get("device_gate"), dict) else {}
            hint_parts: list[str] = []
            if gate_action.get("hint"):
                hint_parts.append(str(gate_action["hint"]))
            hint_parts.append(
                "Make sure the signed MttVDD driver is installed and the monitor is allowed to manage the display topology "
                "(WMIS_VDD_LIFECYCLE=monitor), or use Route 2 ShareWindow."
            )
            raise WMISError(
                VDD_UNAVAILABLE,
                f"Could not attach the virtual display: {res.get('error') or res.get('last_error') or 'attach failed'}",
                details={"lifecycle": res, "device_gate": gate_action or gate_status},
                hint=" ".join(hint_parts),
            )
        return res

    def cleanup_prepared_virtual_desktop(self) -> None:
        """Rollback a prepare_virtual_desktop() attach when the request did not start.

        Works whether or not the monitor process is already running; only detaches when no
        VDD request/approval/session remains so other active VDD work is never disturbed.
        """
        if not self.display_lifecycle.managed:
            return
        if self._vdd_has_work():
            return
        try:
            self.display_lifecycle.ensure_state(False, False)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            state = self.gate.state
            if state in (SessionState.RUNNING, SessionState.PAUSED):
                return self.status()
            if state is SessionState.STARTING:
                raise WMISError(ISOLATION_BUSY, "The isolated desktop session is already starting.")
            if state is SessionState.STOPPING:
                raise WMISError(ISOLATION_BUSY, "The isolated desktop session is stopping.")
            old_worker = self._worker
            self._worker = None
            if old_worker is not None:
                try:
                    old_worker.stop()
                except Exception:
                    pass
            self.snapshot_cache.clear()
            self._latest_frame = None
            self._reset_control_locked()
            self._preview_runtime["rendering"] = False
            self._preview_runtime["has_frame"] = False
            self.gate.set(SessionState.STARTING)
            self._emit_state()
        try:
            worker = self._manager.start()
        except Exception as exc:
            error_dict = exc.to_dict() if isinstance(exc, WMISError) else {"code": "WORKER_START_FAILED", "message": str(exc)}
            with self._lifecycle_lock:
                self._last_error = error_dict
                self.gate.set(SessionState.FAILED)
            self._emit_state()
            raise
        with self._lifecycle_lock:
            self._worker = worker
            self._started_at = time.monotonic()
            self._last_activity = self._started_at
            self._last_error = None
            self.gate.set(SessionState.RUNNING)
        self._emit_state()
        return self.status()

    def pause(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            state = self.gate.state
            if self._control_owner == "user":
                raise WMISError(
                    ISOLATION_USER_TAKEOVER,
                    "The user is controlling the hidden desktop from the preview page.",
                    hint="Release user control in the preview page first.",
                )
            if state is SessionState.PAUSED:
                return self.status()
            if state is not SessionState.RUNNING:
                raise WMISError(
                    ISOLATION_NOT_STARTED if state is SessionState.IDLE else ISOLATION_STOPPED,
                    f"Cannot pause the isolated desktop session while state={state.value}.",
                )
            self.gate.set(SessionState.PAUSED)
        self.mark_latest_frame_stale()
        self._emit_state()
        return self.status()

    def resume(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            state = self.gate.state
            if self._control_owner == "user":
                raise WMISError(
                    ISOLATION_USER_TAKEOVER,
                    "The user is controlling the hidden desktop from the preview page.",
                    hint="Release user control in the preview page first.",
                )
            if state is SessionState.RUNNING:
                return self.status()
            if state is not SessionState.PAUSED:
                raise WMISError(
                    ISOLATION_NOT_STARTED if state is SessionState.IDLE else ISOLATION_STOPPED,
                    f"Cannot resume the isolated desktop session while state={state.value}.",
                )
            self.gate.set(SessionState.RUNNING)
        self._emit_state()
        return self.status()

    def takeover(self) -> dict[str, Any]:
        """User takes control immediately; AI lease is revoked (session stays running)."""
        with self._lifecycle_lock:
            state = self.gate.state
            if state not in (SessionState.RUNNING, SessionState.PAUSED):
                raise WMISError(
                    ISOLATION_NOT_STARTED if state is SessionState.IDLE else ISOLATION_STOPPED,
                    f"Cannot take over control while state={state.value}.",
                )
            self._refresh_control_locked()
            if self._control_owner == "user":
                return self.status()
            self._cancel_control_timer_locked()
            self._control_owner = "user"
            self._control_end_reason = "takeover"
            self._control_request = None
        self._emit_state()
        # Drop any half-finished gesture/popup-swallow state from before the takeover.
        try:
            with self._lifecycle_lock:
                worker = self._worker
            if worker is not None:
                worker.rpc.request("preview.input", {"action": "reset"}, timeout=1.5, mutating=False)
        except Exception:
            pass
        return self.status()

    def release_control(self) -> dict[str, Any]:
        """User ends their takeover. Control stays with the user; AI must request a new lease."""
        with self._lifecycle_lock:
            if self._control_owner != "user":
                return self.status()
            self._control_end_reason = "released"
        self._emit_state()
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            state = self.gate.state
            if state is SessionState.STOPPING:
                raise WMISError(ISOLATION_BUSY, "The isolated desktop session is already stopping.")
            if state in (SessionState.IDLE, SessionState.STOPPED):
                self.gate.set(SessionState.STOPPED)
                self._reset_control_locked()
                was_active = False
            else:
                self._reset_control_locked()
                self.gate.set(SessionState.STOPPING)
                was_active = True
        if not was_active:
            self.shared.release_all()
            try:
                report = self.virtual_desktop.release_all()
                if isinstance(report, dict):
                    self._last_vdd_release = report
            except Exception as exc:  # noqa: BLE001
                self._last_vdd_release = {"ok": False, "failed_sessions": [], "error": str(exc)}
            # Restoring windows happens inside release_all; only detach/disable when it succeeded
            # (restore_failed sessions veto detach/disable inside _detach_vdd_if_idle).
            self._detach_vdd_if_idle()
            self._emit_state()
            return self.status()
        self._emit_state()
        with self._lifecycle_lock:
            worker, self._worker = self._worker, None
        if worker is not None:
            try:
                worker.stop()
            except Exception as exc:
                self._last_error = {"code": WORKER_CRASHED, "message": f"Error during stop: {exc}"}
        # Release VDD sessions outside _lifecycle_lock: release may wait for an in-flight
        # approval whose event emission needs this lock.  Never swallow restore failures.
        try:
            report = self.virtual_desktop.release_all()
            if isinstance(report, dict):
                self._last_vdd_release = report
        except Exception as exc:  # noqa: BLE001
            self._last_vdd_release = {"ok": False, "failed_sessions": [], "error": str(exc)}
        with self._lifecycle_lock:
            self.snapshot_cache.clear()
            self._latest_frame = None
            self._reset_control_locked()
            self.shared.release_all()
            self._preview_runtime["rendering"] = False
            self._preview_runtime["has_frame"] = False
            self.gate.set(SessionState.STOPPED)
        # release_all restored every migrated window successfully: now detach topology and
        # disable the VDD PnP device.  restore_failed sessions keep display + device enabled.
        self._detach_vdd_if_idle()
        self._emit_state()
        return self.status()

    def cleanup(self) -> dict[str, Any]:
        return self.stop()

    def ensure_started(self) -> None:
        state = self.gate.state
        if state is SessionState.IDLE:
            self.start()
            return
        if state is SessionState.STOPPED:
            raise WMISError(
                ISOLATION_STOPPED,
                "The isolated desktop session is stopped; start a new session explicitly.",
                hint="Call IsolationControl(action='start') first.",
            )
        if state is SessionState.FAILED:
            raise WMISError(
                ISOLATION_STOPPED,
                "The isolated desktop session failed previously; start a new session explicitly.",
                hint="Call IsolationControl(action='start') first.",
            )
        if state in (SessionState.STARTING, SessionState.STOPPING):
            raise WMISError(ISOLATION_BUSY, f"Session is busy (state={state.value}).")

    # ------------------------------------------------------------------
    # Worker RPC
    # ------------------------------------------------------------------
    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        mutating: bool = False,
        timeout: float | None = None,
    ) -> Any:
        timeout = timeout if timeout is not None else self.settings.step_timeout
        self.gate.require_running()
        with self._lifecycle_lock:
            self._require_ai_control_locked()
        with self._rpc_lock:
            self.gate.require_running()
            with self._lifecycle_lock:
                self._require_ai_control_locked()
                worker = self._worker
            if worker is None:
                raise WMISError(ISOLATION_NOT_STARTED, "No active hidden-desktop worker.")
            try:
                result = worker.rpc.request(
                    method,
                    params or {},
                    timeout=timeout,
                    mutating=mutating,
                )
            except Exception as exc:
                if isinstance(exc, WMISError):
                    self._last_error = exc.to_dict()
                    if exc.code == WORKER_CRASHED:
                        with self._lifecycle_lock:
                            self.gate.set(SessionState.FAILED)
                        self._emit_state()
                raise
            self._last_activity = time.monotonic()
            return result

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------
    def capture_frame(
        self,
        *,
        scale: float | None = None,
        region: list[int] | None = None,
        display: list[int] | None = None,
        max_image_size: tuple[int, int] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "scale": self.settings.screenshot_scale if scale is None else scale,
            "region": region,
            "display": display,
            "max_image_size": list(max_image_size or self.settings.max_image_size),
        }
        result = self.request(
            "capture.compose",
            params,
            mutating=False,
            timeout=timeout or self.settings.capture_timeout,
        )
        if not isinstance(result, dict) or "meta" not in result or "data" not in result:
            raise WMISError(WORKER_CRASHED, "Worker returned an invalid capture response.")
        meta = result["meta"]
        meta.pop("id", None)
        return {"meta": meta, "data": result["data"]}

    # ------------------------------------------------------------------
    # Preview pipeline helpers (independent from AI tool RPC gate/lock)
    # ------------------------------------------------------------------
    def _preview_worker(self) -> WorkerHandle:
        with self._lifecycle_lock:
            worker = self._worker
            state = self.gate.state
        if worker is None or state in (SessionState.IDLE, SessionState.STOPPED, SessionState.FAILED):
            raise WMISError(ISOLATION_NOT_STARTED, "No active hidden-desktop worker for preview capture.")
        return worker

    def preview_start(self) -> dict[str, Any]:
        worker = self._preview_worker()
        width, height = self._preview_box_locked()
        params = {
            "max_width": width,
            "max_height": height,
            "quality": self.settings.preview_jpeg_quality,
            "fps": float(self._preview_fps),
        }
        try:
            return worker.rpc.request("preview.start", params, timeout=3.0, mutating=False) or {}
        except WMISError as exc:
            self._preview_last_error = exc.to_dict()
            return {"ok": False, "error": exc.to_dict()}

    def preview_stop(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            worker = self._worker
        if worker is None:
            return {"ok": False}
        try:
            return worker.rpc.request("preview.stop", {}, timeout=2.0, mutating=False) or {}
        except Exception:
            return {"ok": False}

    def preview_capture(self, *, timeout: float = 1.2) -> dict[str, Any]:
        worker = self._preview_worker()
        reader = getattr(worker, "frame_reader", None)
        if reader is not None and not reader.is_closed:
            # Dedicated frame channel: the worker pushes frames, we only wait for the next one.
            try:
                frame = reader.next_frame(timeout=max(0.05, float(timeout)))
            except WMISError as exc:
                self._preview_last_error = exc.to_dict()
                self.set_preview_runtime(last_error=exc.to_dict())
                raise
            meta = dict(frame["meta"])
            meta.pop("id", None)
            self._preview_last_error = None
            return {"meta": meta, "data": frame["data"]}
        width, height = self._preview_box_locked()
        params = {
            "max_image_size": [width, height],
            "jpeg_quality": self.settings.preview_jpeg_quality,
        }
        try:
            result = worker.rpc.request("preview.capture", params, timeout=timeout, mutating=False)
        except WMISError as exc:
            self._preview_last_error = exc.to_dict()
            self.set_preview_runtime(last_error=exc.to_dict())
            if exc.code == WORKER_CRASHED:
                mark_failed = False
                with self._lifecycle_lock:
                    if self.gate.state not in (SessionState.STOPPING, SessionState.STOPPED):
                        self.gate.set(SessionState.FAILED)
                        mark_failed = True
                if mark_failed:
                    self._emit_state()
            raise
        if not isinstance(result, dict) or "meta" not in result or "data" not in result:
            raise WMISError(WORKER_CRASHED, "Worker returned an invalid preview capture response.")
        meta = result["meta"]
        meta.pop("id", None)
        self._preview_last_error = None
        return {"meta": meta, "data": result["data"]}

    def preview_diagnostics(self) -> dict[str, Any]:
        """Best-effort render-pipeline counters from the worker (read-only, never raises)."""
        try:
            worker = self._preview_worker()
        except WMISError:
            return {}
        try:
            result = worker.rpc.request("preview.diagnostics", {}, timeout=2.0, mutating=False)
        except Exception:
            return {}
        return result if isinstance(result, dict) else {}

    def preview_input(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._preview_input_lock:
            with self._lifecycle_lock:
                owner = self._control_owner
                state = self.gate.state
                worker = self._worker
            if owner != "user":
                raise WMISError(
                    ISOLATION_TAKEOVER_REQUIRED,
                    "Preview input is disabled: the user does not hold control.",
                    hint="Click '接管控制 / Take Over' before sending mouse or keyboard input.",
                )
            if state not in (SessionState.RUNNING, SessionState.PAUSED):
                raise WMISError(ISOLATION_TAKEOVER_REQUIRED, f"Preview input requires a running session (state={state.value}).")
            if worker is None:
                raise WMISError(ISOLATION_NOT_STARTED, "No active hidden-desktop worker for preview input.")
            started = time.perf_counter()
            action = str(payload.get("action") or "input")
            try:
                buttons = int(payload.get("buttons") or 0)
            except Exception:
                buttons = 0
            passive_move = (
                action == "pointer"
                and str(payload.get("event") or "") == "move"
                and buttons == 0
            )
            details: list[str] = [action]
            for key in ("event", "button", "key", "text"):
                value = payload.get(key)
                if value is not None:
                    details.append(f"{key}={str(value)[:60]!r}")
            if "nx" in payload and "ny" in payload:
                details.append(f"n=({payload.get('nx'):.3f},{payload.get('ny'):.3f})")
            summary = ", ".join(details)
            try:
                result = worker.rpc.request("preview.input", payload, timeout=10.0, mutating=True)
                if not passive_move:
                    # Actual desktop input during an AI consent countdown counts as staying in
                    # control; hovering over the preview does not.
                    with self._lifecycle_lock:
                        if self._control_request is not None and self._control_owner == "user":
                            self._control_request["user_active"] = True
                    self.record_action(
                        f"Preview:{action}",
                        summary,
                        ok=True,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        result_summary=str(result),
                    )
                return result or {}
            except WMISError as exc:
                if not passive_move:
                    self.record_action(
                        f"Preview:{action}",
                        summary,
                        ok=False,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        result_summary=str(exc),
                    )
                raise

    @property
    def worker_info(self) -> dict[str, Any] | None:
        worker = self._worker
        if worker is None:
            return None
        return {
            "pid": worker.pid,
            "desktop_name": worker.desktop_name,
            "session_id": worker.session_id,
            "hello": worker.hello,
            "job_warning": worker.job_warning,
            "uptime": time.monotonic() - worker.started_at,
        }


_default_session: IsolationSession | None = None
_default_lock = threading.Lock()


def get_session(settings: Settings | None = None, *, replace: bool = False) -> IsolationSession:
    global _default_session
    with _default_lock:
        if _default_session is None or replace or (settings is not None and _default_session.settings != settings):
            _default_session = IsolationSession(settings)
        return _default_session


def reset_default_session_for_tests() -> None:
    global _default_session
    with _default_lock:
        old = _default_session
        _default_session = None
    if old is not None:
        try:
            old.stop()
        except Exception:
            pass
