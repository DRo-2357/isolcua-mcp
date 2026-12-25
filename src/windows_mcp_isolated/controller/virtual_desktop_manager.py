"""Virtual desktop (Route 3, VDD) permission manager.

Route 3 is a *virtual desktop* permission, not a window share: after the user
approves the initial permission, the whole non-primary virtual display is the
authorized AI workspace.  It is captured full-screen with WGC; all non-shell
windows on that display (any process) may be observed and receive z-order routed
posted input (client area only, never physical input/clipboard/UIA writes).
An optional window may be migrated at request time; ``attach_window`` then
migrates/authorizes any user window immediately (no second confirmation),
including minimized/hidden windows restored directly onto the virtual display.
AI may also minimize/maximize/restore/close windows on the virtual desktop via
posted WM_SYSCOMMAND/WM_CLOSE.  Same-PID windows newly opened on the physical
desktop are auto-migrated; release/revoke/crash recovery restore every migrated
window and clear the journal.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.shared_desktop import (
    EXCLUDED_CANDIDATE_CLASSES,
    FULL_DISPLAY_INPUT_NOTE,
    ROUTE_SHARED_VDD,
    ROUTE_NAMES,
    SHARED_VDD_LIMITATIONS,
    SHELL_WINDOW_CLASSES,
    _UiaWorker,
    _add_stage,
    _child_at_point,
    _client_screen_rect,
    _point_in_rect,
    _rect_dict,
    _same_pid_top_windows,
    _snapshot_walk,
    ensure_controller_log,
)
from windows_mcp_isolated.controller.virtual_display import (
    VddJournal,
    journal_path,
    monitor_index_for_display,
    probe_virtual_display,
    snapshot_topology,
)
from windows_mcp_isolated.controller.window_mover import (
    WindowMoveError,
    move_window_to_display,
    restore_window,
    restore_window_records,
    save_window_state,
)
from windows_mcp_isolated.errors import (
    CAPTURE_UNAVAILABLE,
    ELEMENT_NOT_FOUND,
    INVALID_ARGUMENT,
    LABEL_NOT_FOUND,
    LABEL_STALE,
    SHARE_READ_ONLY,
    SHARE_REQUEST_NOT_FOUND,
    TIMEOUT,
    UIA_UNAVAILABLE,
    UNSUPPORTED_INTERACTION,
    VDD_UNAVAILABLE,
    WINDOW_NOT_FOUND,
    WINDOW_NOT_RENDERABLE,
    WINDOW_NOT_SHARED,
    WINDOW_YIELDED,
    WMISError,
)
from windows_mcp_isolated.runtime import desktop_api as api

import logging

logger = logging.getLogger("wmis.controller")


def _route_name(route: str) -> str:
    return ROUTE_NAMES.get(route, ROUTE_NAMES[ROUTE_SHARED_VDD])


@dataclass
class VirtualDesktopSession:
    session_id: str
    scope: str = "observe"  # observe | interact
    state: str = "active"  # active | yielded
    state_reason: str = ""
    created_at: float = field(default_factory=time.time)
    last_action_at: float | None = None
    display: dict[str, Any] = field(default_factory=dict)
    approved_by: str = ""
    capture_backend: str = "wgc-monitor"
    vdd_monitor_index: int = 0
    vdd_topology_before: list[dict[str, Any]] = field(default_factory=list)
    vdd_restore_status: str = ""
    allowed_pids: set[int] = field(default_factory=set)
    allowed_windows: dict[int, dict[str, Any]] = field(default_factory=dict)
    root_windows: set[int] = field(default_factory=set)
    baseline_pid_windows: set[int] = field(default_factory=set)
    moved_windows: list[dict[str, Any]] = field(default_factory=list)
    adopt_failed: set[int] = field(default_factory=set)
    wgc_session: Any = field(default=None, repr=False, compare=False)
    labels: dict[int, dict[str, Any]] = field(default_factory=dict)
    uia_interactive: int | None = None
    pointer: dict[str, Any] = field(
        default_factory=lambda: {
            "visible": False,
            "x": 0,
            "y": 0,
            "down": False,
            "seq": 0,
            "press_seq": 0,
            "press_ts": 0.0,
            "action": "",
            "source": "vdd",
        }
    )

    @property
    def share_id(self) -> str:
        """Frame/preview key alias: the single VDD session is keyed by its session id."""
        return self.session_id

    def display_rect_dict(self) -> dict[str, int]:
        return dict((self.display or {}).get("rect") or {})

    def public(self) -> dict[str, Any]:
        display = self.display or {}
        return {
            "session_id": self.session_id,
            # The monitor preview pipeline keys frames/sources by share_id; for the
            # single active virtual desktop session it equals the session id.
            "share_id": self.session_id,
            "route": ROUTE_SHARED_VDD,
            "route_name": _route_name(ROUTE_SHARED_VDD),
            "share_mode": "virtual-display",
            "scope": self.scope,
            "state": self.state,
            "state_reason": self.state_reason,
            "created_at": self.created_at,
            "last_action_at": self.last_action_at,
            "uia_interactive": self.uia_interactive,
            "capture_backend": self.capture_backend,
            "approved_by": self.approved_by,
            "display_device": str(display.get("device", "")),
            "display_rect": dict(display.get("rect") or {}),
            "display": {
                "device": str(display.get("device", "")),
                "rect": dict(display.get("rect") or {}),
                "work_rect": dict(display.get("work_rect") or {}),
                "attached": True,
                "monitor_index": int(self.vdd_monitor_index or 0),
                "safe": bool(display.get("safe", True)),
            },
            "allowed_pids": sorted(int(pid) for pid in self.allowed_pids),
            "allowed_windows": [dict(meta) for meta in self.allowed_windows.values()],
            "root_windows": sorted(int(hwnd) for hwnd in self.root_windows),
            "moved_windows": [
                {
                    "hwnd": int(item.get("hwnd", 0)),
                    "pid": int(item.get("pid") or 0),
                    "class_name": str(item.get("class_name") or ""),
                    "added_by": str(item.get("added_by") or ""),
                    "auto_adopted": bool(item.get("auto_adopted", False)),
                }
                for item in self.moved_windows
            ],
            "vdd_restore_status": self.vdd_restore_status,
            "limitations": list(SHARED_VDD_LIMITATIONS),
            "fallback_reason": "",
        }


class VirtualDesktopManager:
    """Controller-side manager for Route 3 virtual-desktop permissions."""

    def __init__(self, settings: Settings, *, on_event: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.settings = settings
        api.set_dpi_awareness()
        self._lock = threading.RLock()
        # Re-entrant: evaluation may adopt newly opened same-app windows while the
        # caller already holds the operation lock.
        self._op_lock = threading.RLock()
        self._sessions: dict[str, VirtualDesktopSession] = {}
        self._candidates: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, Any] | None = None
        self._pending_timer: threading.Timer | None = None
        self._request_counter = 0
        self._session_counter = 0
        self._approval_counter = 0
        self._approvals_active: dict[str, dict[str, Any]] = {}
        self._approval_last: dict[str, Any] | None = None
        self._approving: dict[str, Any] | None = None
        self._approval_threads: list[threading.Thread] = []
        self._uia: _UiaWorker | None = None
        self._on_event = on_event
        self._vdd_journal: VddJournal | None = None
        ensure_controller_log(self.settings)
        try:
            self._vdd_journal = VddJournal(journal_path(self.settings))
            self._reconcile_vdd_journal()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Journal / events
    # ------------------------------------------------------------------
    def _journal(self) -> VddJournal:
        with self._lock:
            if self._vdd_journal is None:
                self._vdd_journal = VddJournal(journal_path(self.settings))
            return self._vdd_journal

    def _emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        callback = self._on_event
        if callback is None:
            return
        try:
            callback(kind, payload)
        except Exception:
            pass

    def _reconcile_vdd_journal(self) -> None:
        journal = self._vdd_journal
        if journal is None:
            return
        entries = journal.load()
        for entry in entries:
            session_id = str(entry.get("session_id") or entry.get("share_id") or "")
            records = VddJournal.window_records(entry)
            if not session_id or not records:
                if session_id:
                    journal.remove(session_id)
                continue
            results = restore_window_records(records, restore_fn=restore_window)
            failures = [res for res in results if not res.get("restored")]
            if not failures:
                journal.remove(session_id)
                self._emit_event(
                    "vdd_reconcile",
                    {
                        "session_id": session_id,
                        "restored": True,
                        "restored_count": len(results),
                        "result_summary": "restored windows from previous virtual desktop session",
                    },
                )
            else:
                failed_by_hwnd = {int(res.get("hwnd") or 0): res.get("reason", "restore_failed") for res in failures}
                updated_records = []
                for record in records:
                    rec = dict(record)
                    hwnd = int(rec.get("hwnd") or 0)
                    if hwnd in failed_by_hwnd:
                        rec["reconcile_failure"] = failed_by_hwnd[hwnd]
                        rec["restore_failure"] = failed_by_hwnd[hwnd]
                        rec["phase"] = "restore_failed"
                    updated_records.append(rec)
                journal.upsert(
                    {
                        **entry,
                        "session_id": session_id,
                        "share_id": session_id,
                        "windows": updated_records,
                        "reconcile_failure": failures[0].get("reason", "restore_failed"),
                    }
                )
                self._emit_event(
                    "vdd_reconcile",
                    {
                        "session_id": session_id,
                        "restored": False,
                        "failed_count": len(failures),
                        "reason": failures[0].get("reason", "restore_failed"),
                    },
                )

    # ------------------------------------------------------------------
    # Candidate discovery (for optional window migration)
    # ------------------------------------------------------------------
    def list_candidates(self, *, include_all: bool = False) -> list[dict[str, Any]]:
        own_pid = int(api.kernel32.GetCurrentProcessId())
        items: list[dict[str, Any]] = []
        new_map: dict[str, dict[str, Any]] = {}
        for hwnd in api.enum_windows():
            try:
                if not api.is_window(hwnd) or not api.is_window_visible(hwnd):
                    continue
                cloaked = bool(api.is_window_cloaked(hwnd))
                pid = api.get_window_pid(hwnd)
                if pid == own_pid or pid <= 0:
                    continue
                cls = api.get_class_name(hwnd)
                if cls in EXCLUDED_CANDIDATE_CLASSES:
                    continue
                minimized = api.is_iconic(hwnd)
                rect = api.get_window_normal_rect(hwnd) if minimized else api.get_window_rect(hwnd)
                if rect.width() < 40 or rect.height() < 40:
                    continue
                title = api.get_window_text(hwnd)
                if not title and not include_all:
                    continue
                exe_path = api.get_process_path(pid)
                exe = exe_path.replace("/", "\\").split("\\")[-1] if exe_path else ""
                window_id = f"win-{int(hwnd):x}"
                entry = {
                    "window_id": window_id,
                    "hwnd": int(hwnd),
                    "pid": int(pid),
                    "exe": exe,
                    "title": title,
                    "class_name": cls,
                    "rect": rect.to_dict(),
                    "minimized": minimized,
                    "cloaked": cloaked,
                }
                items.append(entry)
                new_map[window_id] = entry
            except Exception:
                continue
            if len(items) >= 80:
                break
        with self._lock:
            self._candidates = new_map
        return [{k: v for k, v in item.items() if k != "hwnd"} for item in items]

    def _candidate(self, window_id: str) -> dict[str, Any]:
        with self._lock:
            cand = self._candidates.get(window_id)
        if cand is None:
            self.list_candidates(include_all=True)
            with self._lock:
                cand = self._candidates.get(window_id)
        if cand is None:
            raise WMISError(
                WINDOW_NOT_FOUND,
                f"Window candidate {window_id!r} was not found on the user's desktop.",
                hint="Call VirtualDesktop(action='list') again and pick a current window_id.",
            )
        if not api.is_window(cand["hwnd"]) or not api.is_window_visible(cand["hwnd"]):
            raise WMISError(WINDOW_NOT_FOUND, f"Window candidate {window_id!r} is no longer available.")
        return cand

    # ------------------------------------------------------------------
    # Requests / user approval (immediate ack + async execution)
    # ------------------------------------------------------------------
    def _preflight_display(self) -> tuple[dict[str, Any], dict[str, Any], int]:
        vdd_mode = str(self.settings.vdd_mode or "off").lower()
        if vdd_mode == "off":
            raise WMISError(
                VDD_UNAVAILABLE,
                "Virtual desktop (Route 3) is disabled (WMIS_VDD_MODE=off).",
                hint="Use ShareWindow(action='start', window_id=..., placement='keep') for Route 2 window-level sharing, or set WMIS_VDD_MODE=prefer|require.",
            )
        probe = probe_virtual_display(self.settings)
        if not probe.get("available"):
            raise WMISError(
                VDD_UNAVAILABLE,
                f"No safe virtual display is available ({probe.get('reason') or 'unavailable'}).",
                details=probe,
                hint="Install the signed Virtual-Display-Driver (MttVDD), keep the virtual monitor non-primary and non-overlapping, and make sure the monitor/display lifecycle attached it. Route 2 ShareWindow remains available.",
            )
        from windows_mcp_isolated.runtime.wgc_capture import wgc_available

        if not wgc_available():
            raise WMISError(
                VDD_UNAVAILABLE,
                "Windows Graphics Capture (windows-capture) is unavailable.",
                details={"reason": "wgc_unavailable", "probe": probe},
                hint="Install the windows-capture dependency (uv sync); Route 2 ShareWindow does not need WGC.",
            )
        display = probe.get("selected") or {}
        try:
            monitor_index = monitor_index_for_display(display)
        except Exception as exc:  # noqa: BLE001
            raise WMISError(
                VDD_UNAVAILABLE,
                f"Could not map the virtual display to a WGC monitor index: {exc}",
                details={"reason": "monitor_mapping_failed", "probe": probe},
            ) from exc
        return probe, display, int(monitor_index)

    def request_virtual_desktop(
        self,
        *,
        scope: str = "observe",
        reason: str = "",
        window_id: str | None = None,
    ) -> dict[str, Any]:
        scope = (scope or "observe").strip().lower()
        if scope not in {"observe", "interact"}:
            raise ValueError("scope must be 'observe' or 'interact'")
        with self._lock:
            existing = next(iter(self._sessions.values()), None)
        if existing is not None:
            if window_id:
                return self.attach_window(window_id, scope=scope, reason=reason)
            return {"status": "already_active", "session": existing.public()}
        probe, display, monitor_index = self._preflight_display()
        cand = self._candidate(window_id) if window_id else None
        countdown = max(0.0, float(self.settings.shared_consent_countdown_seconds))
        with self._lock:
            self._request_counter += 1
            now_mono = time.monotonic()
            now_wall = time.time()
            request: dict[str, Any] = {
                "id": self._request_counter,
                "kind": "virtual_desktop",
                "scope": scope,
                "window_id": cand["window_id"] if cand else "",
                "hwnd": int(cand["hwnd"]) if cand else 0,
                "pid": int(cand["pid"]) if cand else 0,
                "exe": cand["exe"] if cand else "",
                "title": cand["title"] if cand else "",
                "class_name": cand["class_name"] if cand else "",
                "route": ROUTE_SHARED_VDD,
                "route_name": _route_name(ROUTE_SHARED_VDD),
                "share_mode": "virtual-display",
                "display_device": str(display.get("device", "")),
                "display_rect": dict(display.get("rect") or {}),
                "monitor_index": int(monitor_index),
                "will_move_window": bool(cand),
                "will_share_full_display": True,
                "limitations": list(SHARED_VDD_LIMITATIONS),
                "fallback_reason": "",
                "reason": str(reason or ""),
                "created_at": now_wall,
                "expires_mono": now_mono + countdown,
                "expires_at": now_wall + countdown,
            }
            self._cancel_pending_timer_locked()
            self._pending = request
            if countdown > 0:
                timer = threading.Timer(countdown, self._on_pending_timer, args=(int(request["id"]),))
                timer.daemon = True
                self._pending_timer = timer
                timer.start()
            public_request = self._public_pending_locked(request)
        return {
            "status": "pending_user_approval",
            "request": public_request,
            "note": (
                "Waiting for the user to approve virtual desktop (VDD) permission in the monitor window; "
                "if nobody answers, it is approved automatically after the countdown. AI cannot approve its own request. "
                "The whole virtual display is shared (full-screen WGC capture, including same-app popups/menus/dialogs); "
                "any specified window is moved onto it and restored on release/revoke."
            ),
        }

    def attach_window(self, window_id: str, *, scope: str = "observe", reason: str = "") -> dict[str, Any]:
        """Immediately migrate/authorize a user window inside the already approved VDD session.

        Whole-virtual-desktop permission means no per-window confirmation is needed after
        the initial VirtualDesktop approval: any window (any PID) can be migrated now.
        Minimized/hidden windows are restored directly onto the virtual display; the
        original minimized/hidden placement is kept in the journal for restore on release.
        """
        scope = (scope or "observe").strip().lower()
        if scope not in {"observe", "interact"}:
            raise ValueError("scope must be 'observe' or 'interact'")
        with self._op_lock:
            with self._lock:
                session = next(iter(self._sessions.values()), None)
            if session is None:
                raise WMISError(
                    WINDOW_NOT_SHARED,
                    "No active virtual desktop session; request virtual desktop permission first.",
                    hint="Call VirtualDesktop(action='request', scope=...) and wait for approval.",
                )
            if scope == "interact" and session.scope != "interact":
                raise WMISError(
                    SHARE_READ_ONLY,
                    "This virtual desktop was authorized for observation only; attaching does not upgrade the scope.",
                    hint="Ask the user to approve VirtualDesktop(action='request', scope='interact').",
                )
            cand = self._candidate(window_id)
            hwnd = int(cand["hwnd"])
            if hwnd in session.allowed_windows or any(int(item.get("hwnd", 0) or 0) == hwnd for item in session.moved_windows):
                return {"status": "already_allowed", "session": session.public()}
            stages: dict[str, float] = {}
            t0 = time.perf_counter()
            self._attach_window_to_session(
                session,
                {
                    "hwnd": hwnd,
                    "window_id": cand["window_id"],
                    "pid": int(cand["pid"]),
                    "class_name": str(cand.get("class_name") or ""),
                    "title": str(cand.get("title") or ""),
                    "scope": session.scope,
                },
                added_by="attach_window",
                stages=stages,
            )
            with self._lock:
                session.labels.clear()
                session.state = "active"
                session.state_reason = ""
                public = session.public()
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            logger.info(
                "VirtualDesktop:attach session=%s window_id=%s hwnd=%s pid=%s duration_ms=%.1f stages=%s",
                session.session_id,
                window_id,
                hwnd,
                cand["pid"],
                duration_ms,
                stages,
            )
            self._emit_event(
                "vdd_attach",
                {
                    "session_id": session.session_id,
                    "window_id": window_id,
                    "hwnd": hwnd,
                    "pid": int(cand["pid"]),
                    "duration_ms": duration_ms,
                    "stages": stages,
                    "result_summary": f"window {window_id} migrated into virtual desktop {session.session_id}",
                },
            )
            return {
                "status": "approved",
                "attached": True,
                "session_id": session.session_id,
                "session": public,
                "window_id": window_id,
                "hwnd": hwnd,
                "duration_ms": duration_ms,
                "stages": stages,
            }

    def _cancel_pending_timer_locked(self) -> None:
        timer, self._pending_timer = self._pending_timer, None
        if timer is not None:
            timer.cancel()

    @staticmethod
    def _public_pending_locked(request: dict[str, Any]) -> dict[str, Any]:
        remaining = max(0.0, float(request["expires_mono"]) - time.monotonic())
        public = {k: v for k, v in request.items() if k not in {"hwnd", "expires_mono"}}
        public["remaining_seconds"] = round(remaining, 3)
        public["expires_at"] = round(time.time() + remaining, 3)
        public["auto_approve"] = True
        public.setdefault("route", ROUTE_SHARED_VDD)
        public["route_name"] = _route_name(ROUTE_SHARED_VDD)
        public.setdefault("limitations", list(SHARED_VDD_LIMITATIONS))
        return public

    def pending_request(self) -> dict[str, Any] | None:
        with self._lock:
            pending = self._pending
            if pending is None:
                return None
            if time.monotonic() >= float(pending["expires_mono"]):
                self._pending = None
                self._cancel_pending_timer_locked()
                already = any(
                    int(a.get("request_id", -1)) == int(pending["id"]) and a.get("state") == "approving"
                    for a in self._approvals_active.values()
                )
                if not already:
                    self._start_approval_locked(pending, source="auto_countdown")
                return None
            return self._public_pending_locked(pending)

    def _on_pending_timer(self, request_id: int) -> None:
        with self._lock:
            self._pending_timer = None
            request = self._pending
            if request is None or int(request["id"]) != int(request_id):
                return
            remaining = float(request["expires_mono"]) - time.monotonic()
            if remaining > 0.005:
                timer = threading.Timer(remaining, self._on_pending_timer, args=(int(request["id"]),))
                timer.daemon = True
                self._pending_timer = timer
                timer.start()
                return
            self._pending = None
            already = any(
                int(a.get("request_id", -1)) == int(request["id"]) and a.get("state") == "approving"
                for a in self._approvals_active.values()
            )
            if not already:
                self._start_approval_locked(request, source="auto_countdown")

    # ------------------------------------------------------------------
    # Approval jobs
    # ------------------------------------------------------------------
    def _public_approval_locked(self, approval: dict[str, Any] | None = None) -> dict[str, Any] | None:
        record = approval
        if record is None:
            active = [a for a in self._approvals_active.values() if a.get("state") == "approving"]
            if active:
                record = sorted(active, key=lambda a: a.get("_started_seq", 0))[-1]
            else:
                record = self._approval_last
        if record is None:
            return None
        out = {k: v for k, v in record.items() if not str(k).startswith("_")}
        out["stages"] = dict(record.get("stages") or {})
        if out.get("state") == "approving":
            started = record.get("_started_perf")
            if started is not None:
                out["elapsed_ms"] = round(max(0.0, (time.perf_counter() - float(started)) * 1000.0), 1)
        return out

    def _start_approval_locked(self, pending: dict[str, Any], *, source: str) -> dict[str, Any]:
        self._approval_counter += 1
        approval_id = f"va{self._approval_counter}"
        now = time.time()
        approval: dict[str, Any] = {
            "approval_id": approval_id,
            "request_id": int(pending.get("id") or 0),
            "kind": str(pending.get("kind") or "virtual_desktop"),
            "source": str(source or "user_api"),
            "state": "approving",
            "stage": "starting",
            "started_at": now,
            "request_received_at": float(pending.get("created_at") or now),
            "completed_at": None,
            "duration_ms": None,
            "stages": {},
            "error": "",
            "code": "",
            "session_id": "",
            "session": None,
            "_started_perf": time.perf_counter(),
            "_started_seq": self._approval_counter,
        }
        self._approvals_active[approval_id] = approval
        self._approval_last = approval
        self._approving = approval
        thread = threading.Thread(
            target=self._run_approval,
            args=(pending, approval),
            name=f"wmis-vdd-approve-{approval_id}",
            daemon=True,
        )
        self._approval_threads.append(thread)
        thread.start()
        return approval

    def _run_approval(self, pending: dict[str, Any], approval: dict[str, Any]) -> None:
        start_perf = float(approval.get("_started_perf") or time.perf_counter())
        stages: dict[str, float] = approval["stages"]
        result: dict[str, Any] | None = None
        error: Exception | None = None
        try:
            approval["stage"] = "granting"
            result = self._execute_request(pending, approval=approval)
            approval["state"] = "approved"
            approval["stage"] = "done"
            session_public = result.get("session") if isinstance(result, dict) else None
            if isinstance(session_public, dict):
                approval["session_id"] = str(session_public.get("session_id") or session_public.get("share_id") or "")
                approval["session"] = session_public
        except Exception as exc:  # noqa: BLE001
            error = exc
            approval["state"] = "failed"
            approval["stage"] = "failed"
            approval["error"] = str(exc)
            approval["code"] = str(getattr(exc, "code", "ERROR"))
        finally:
            approval["duration_ms"] = round(max(0.0, (time.perf_counter() - start_perf) * 1000.0), 1)
            approval["completed_at"] = time.time()
            approval.pop("_started_perf", None)
            with self._lock:
                self._approvals_active.pop(approval["approval_id"], None)
                if self._approving is approval:
                    self._approving = None
                if len(self._approval_threads) > 32:
                    self._approval_threads = [t for t in self._approval_threads if t.is_alive()][-16:]
            ok = error is None
            logger.info(
                "VirtualDesktop:approve approval_id=%s request_id=%s kind=%s source=%s ok=%s duration_ms=%.1f stages=%s%s",
                approval.get("approval_id"),
                approval.get("request_id"),
                approval.get("kind"),
                approval.get("source"),
                ok,
                float(approval.get("duration_ms") or 0.0),
                approval.get("stages") or {},
                "" if ok else f" error={approval.get('error')}",
            )
            self._emit_event(
                "approval",
                {
                    "manager": "virtual_desktop",
                    "ok": ok,
                    "approval_id": approval.get("approval_id"),
                    "request_id": approval.get("request_id"),
                    "source": approval.get("source"),
                    "duration_ms": approval.get("duration_ms"),
                    "stages": dict(approval.get("stages") or {}),
                    "session_id": approval.get("session_id") or "",
                    "error": approval.get("error") or "",
                    "code": approval.get("code") or "",
                    "result_summary": (
                        f"virtual desktop {approval.get('session_id')} approved by {approval.get('source')} "
                        f"in {approval.get('duration_ms')} ms"
                        if ok
                        else f"virtual desktop approval failed ({approval.get('code')}): {approval.get('error')}"
                    ),
                },
            )
            if approval.get("source") == "auto_countdown":
                self._emit_event(
                    "vdd_auto_approve",
                    {
                        "ok": ok,
                        "request_id": pending.get("id"),
                        "scope": pending.get("scope"),
                        "duration_ms": approval.get("duration_ms") or 0.0,
                        "result_summary": (
                            f"virtual desktop {approval.get('session_id')} granted after consent countdown"
                            if ok
                            else f"auto approval failed: {approval.get('error')}"
                        ),
                    },
                )
            self._emit_event("state", {"reason": "approval"})

    def approve_request(self, request_id: int | None = None, *, source: str = "user_api") -> dict[str, Any]:
        source = str(source or "user_api")
        if source not in {"user_click", "user_api"}:
            source = "user_api"
        with self._lock:
            pending = self._pending
            if pending is None:
                active = [
                    a
                    for a in self._approvals_active.values()
                    if a.get("state") == "approving"
                    and (request_id is None or int(a.get("request_id", -1)) == int(request_id))
                ]
                if active:
                    record = active[-1]
                    return {
                        "status": "approving",
                        "approval_id": record["approval_id"],
                        "approval": self._public_approval_locked(record),
                        "source": record.get("source", source),
                        "already_in_progress": True,
                    }
                raise WMISError(SHARE_REQUEST_NOT_FOUND, "No pending virtual desktop request to approve.")
            if request_id is not None and int(request_id) != int(pending["id"]):
                raise WMISError(SHARE_REQUEST_NOT_FOUND, f"Pending virtual desktop request id {request_id!r} does not match.")
            self._pending = None
            self._cancel_pending_timer_locked()
            approval = self._start_approval_locked(pending, source=source)
            return {
                "status": "approving",
                "approval_id": approval["approval_id"],
                "approval": self._public_approval_locked(approval),
                "source": source,
            }

    def deny_request(self, request_id: int | None = None) -> dict[str, Any]:
        with self._lock:
            pending = self._pending
            if pending is None:
                raise WMISError(SHARE_REQUEST_NOT_FOUND, "No pending virtual desktop request to deny.")
            if request_id is not None and int(request_id) != int(pending["id"]):
                raise WMISError(SHARE_REQUEST_NOT_FOUND, f"Pending virtual desktop request id {request_id!r} does not match.")
            self._pending = None
            self._cancel_pending_timer_locked()
        return {"status": "denied"}

    # ------------------------------------------------------------------
    # Domain operations (run inside approval job / user actions)
    # ------------------------------------------------------------------
    def _start_monitor_wgc(self, session: VirtualDesktopSession) -> bool:
        try:
            from windows_mcp_isolated.runtime.wgc_capture import WgcMonitorSession

            display = session.display or {}
            index = int(session.vdd_monitor_index or 0)
            if index <= 0:
                index = int(monitor_index_for_display(display))
            fps = max(1.0, float(self.settings.preview_fps))
            interval_ms = max(33, int(round(1000.0 / fps)))
            wgc = WgcMonitorSession(
                index,
                minimum_update_interval_ms=interval_ms,
                cursor_capture=False,
                draw_border=False,
            )
            wgc.wait_for_frame(0.8)
            frame = wgc.latest_frame(max_age_s=None)
            rect = display.get("rect") or {}
            exp_w = int(rect.get("width", 0) or 0)
            exp_h = int(rect.get("height", 0) or 0)
            mismatch = bool(frame is not None and exp_w and exp_h and (frame.width != exp_w or frame.height != exp_h))
            if frame is None or wgc.closed or wgc.error is not None or mismatch:
                reason = wgc.error or ("frame size mismatch" if mismatch else "no frame")
                try:
                    wgc.close()
                except Exception:
                    pass
                raise RuntimeError(reason)
            session.wgc_session = wgc
            session.vdd_monitor_index = index
            session.capture_backend = "wgc-monitor"
            return True
        except Exception as exc:  # noqa: BLE001
            session.wgc_session = None
            session.capture_backend = "wgc-monitor"
            self._emit_event(
                "vdd_monitor_wgc_failed",
                {
                    "session_id": session.session_id,
                    "error": str(exc),
                    "result_summary": "WGC monitor capture unavailable",
                },
            )
            return False

    def _close_wgc(self, session: VirtualDesktopSession) -> None:
        wgc = session.wgc_session
        session.wgc_session = None
        if wgc is not None:
            try:
                wgc.close()
            except Exception:
                pass

    def _journal_entry_for_session(self, session: VirtualDesktopSession, *, phase: str = "placed") -> dict[str, Any]:
        return {
            "session_id": session.session_id,
            "share_id": session.session_id,
            "display": session.display or {},
            "topology_before": list(session.vdd_topology_before or []),
            "phase": phase,
            "moved_at": time.time(),
            "windows": [dict(record) for record in session.moved_windows],
        }

    def _sync_session_journal(self, session: VirtualDesktopSession, *, phase: str = "placed") -> None:
        if not session.moved_windows:
            return
        self._journal().upsert(self._journal_entry_for_session(session, phase=phase))

    def _baseline_pid_windows_for(self, pid: int, display_rect: tuple[int, int, int, int], exclude_hwnd: int = 0) -> set[int]:
        baseline: set[int] = set()
        for other in api.enum_windows():
            try:
                if other == exclude_hwnd or not api.is_window(other) or not api.is_window_visible(other):
                    continue
                if api.get_window_pid(other) != pid:
                    continue
                rect = api.get_window_rect(other)
                if rect.width() < 60 or rect.height() < 40:
                    continue
                if not self._window_intersects_display(rect, display_rect):
                    baseline.add(int(other))
            except Exception:
                continue
        return baseline

    def _attach_window_to_session(
        self,
        session: VirtualDesktopSession,
        pending: dict[str, Any],
        *,
        added_by: str,
        stages: dict[str, float] | None = None,
    ) -> None:
        hwnd = int(pending["hwnd"])
        pid = int(pending.get("pid") or 0)
        if not api.is_window(hwnd):
            raise WMISError(WINDOW_NOT_FOUND, "The window to migrate no longer exists.")
        if api.is_window_cloaked(hwnd):
            raise WMISError(
                VDD_UNAVAILABLE,
                "The window is on another Windows virtual desktop (cloaked) and cannot be moved to the virtual desktop.",
                details={"reason": "window_cloaked_other_virtual_desktop"},
            )
        display = session.display or {}
        if not display:
            raise WMISError(VDD_UNAVAILABLE, "The virtual desktop has no display.")
        if added_by != "auto_adopted":
            t0 = time.perf_counter()
            try:
                saved = save_window_state(hwnd)
            except Exception as exc:  # noqa: BLE001
                raise WMISError(VDD_UNAVAILABLE, f"Could not read the window placement: {exc}") from exc
            _add_stage(stages, "save_state", (time.perf_counter() - t0) * 1000)
        else:
            saved = save_window_state(hwnd)
        record: dict[str, Any] = {
            "hwnd": hwnd,
            "window_id": str(pending.get("window_id") or f"win-{hwnd:x}"),
            "pid": pid,
            "class_name": str(pending.get("class_name") or ""),
            "title": str(pending.get("title") or ""),
            "saved": saved,
            "phase": "moving",
            "moved_at": time.time(),
            "added_by": added_by,
        }
        if added_by == "auto_adopted":
            record["auto_adopted"] = True
        with self._lock:
            session.moved_windows.append(record)
            t0 = time.perf_counter()
            self._sync_session_journal(session, phase="moving")
            _add_stage(stages, "journal", (time.perf_counter() - t0) * 1000)

        def _drop_record() -> None:
            with self._lock:
                session.moved_windows = [item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) != hwnd]
                self._sync_session_journal(session, phase="placed")

        try:
            t0 = time.perf_counter()
            # Restore minimized/hidden windows directly onto the virtual display (option 2:
            # whole virtual desktop is the AI workspace; original placement stays in `saved`).
            moved = move_window_to_display(hwnd, display, restore_minimized=True)
            _add_stage(stages, "move_window", (time.perf_counter() - t0) * 1000)
        except WindowMoveError as exc:
            _drop_record()
            raise WMISError(
                VDD_UNAVAILABLE,
                str(exc),
                details={"reason": exc.reason, "result": exc.result},
                hint="The window was not moved; its original placement is kept.",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            restore_window(hwnd, saved)
            _drop_record()
            raise WMISError(VDD_UNAVAILABLE, f"Failed to move the window to the virtual desktop: {exc}") from exc
        saved_final = moved.get("saved") or saved
        display_rect = self._display_rect_tuple(session)
        with self._lock:
            for item in session.moved_windows:
                if int(item.get("hwnd", 0) or 0) == hwnd:
                    item.update({"saved": saved_final, "phase": "placed", "placed_rect": _rect_dict(hwnd)})
            session.allowed_pids.add(pid)
            session.root_windows.add(hwnd)
            session.allowed_windows[hwnd] = {
                "hwnd": hwnd,
                "window_id": record["window_id"],
                "pid": pid,
                "class_name": record["class_name"],
                "title": record["title"],
                "scope": str(pending.get("scope") or session.scope),
                "added_by": added_by,
                "moved": True,
            }
            if display_rect is not None:
                session.baseline_pid_windows |= self._baseline_pid_windows_for(pid, display_rect, exclude_hwnd=hwnd)
            session.labels.clear()
            session.state = "active"
            session.state_reason = ""
            t0 = time.perf_counter()
            self._sync_session_journal(session, phase="placed")
            _add_stage(stages, "journal", (time.perf_counter() - t0) * 1000)

    def _execute_request(self, pending: dict[str, Any], *, approval: dict[str, Any]) -> dict[str, Any]:
        stages: dict[str, float] | None = approval.get("stages")
        source = str(approval.get("source") or "")
        kind = str(pending.get("kind") or "virtual_desktop")
        with self._op_lock:
            if kind == "attach_window":
                session = self._sessions.get(str(pending.get("session_id") or ""))
                if session is None:
                    raise WMISError(WINDOW_NOT_SHARED, "The virtual desktop session is no longer active.")
                approval["stage"] = "migrating_window"
                self._attach_window_to_session(session, pending, added_by="attach_window", stages=stages)
                with self._lock:
                    if str(pending.get("scope") or "") == "interact":
                        session.scope = "interact"
                    session.state = "active"
                    session.state_reason = ""
                    public = session.public()
                return {"status": "approved", "session": public, "joined_session_id": session.session_id}

            # New virtual desktop session: probe again, then establish WGC monitor capture
            # first (fail fast without migrating anything if capture is unavailable).
            t0 = time.perf_counter()
            probe = probe_virtual_display(self.settings)
            _add_stage(stages, "probe_display", (time.perf_counter() - t0) * 1000)
            display = probe.get("selected")
            if not probe.get("available") or not display or not display.get("safe"):
                raise WMISError(
                    VDD_UNAVAILABLE,
                    f"No safe virtual display is available ({probe.get('reason') or 'unavailable'}).",
                    details=probe,
                )
            device = str(display.get("device", ""))
            with self._lock:
                existing = next(
                    (
                        s
                        for s in self._sessions.values()
                        if str((s.display or {}).get("device", "")) == device
                    ),
                    None,
                )
            if existing is not None:
                if int(pending.get("hwnd") or 0):
                    self._attach_window_to_session(existing, pending, added_by="request", stages=stages)
                    with self._lock:
                        if str(pending.get("scope") or "") == "interact":
                            existing.scope = "interact"
                        existing.state = "active"
                        existing.state_reason = ""
                        public = existing.public()
                    return {"status": "approved", "session": public, "joined_session_id": existing.session_id}
                with self._lock:
                    existing.approved_by = source
                    public = existing.public()
                return {"status": "approved", "session": public, "joined_session_id": existing.session_id}

            approval["stage"] = "starting_capture"
            with self._lock:
                self._session_counter += 1
                session_id = f"vdd{self._session_counter}"
            t0 = time.perf_counter()
            try:
                monitor_index = int(pending.get("monitor_index") or 0) or int(monitor_index_for_display(display))
            except Exception as exc:  # noqa: BLE001
                raise WMISError(VDD_UNAVAILABLE, f"Could not map the virtual display to WGC: {exc}") from exc
            t0 = time.perf_counter()
            topology_before = snapshot_topology(self.settings)
            session = VirtualDesktopSession(
                session_id=session_id,
                scope=str(pending.get("scope") or "observe"),
                display=dict(display),
                approved_by=source,
                vdd_monitor_index=monitor_index,
                vdd_topology_before=topology_before,
            )
            if not self._start_monitor_wgc(session):
                raise WMISError(
                    VDD_UNAVAILABLE,
                    "Virtual display capture (WGC monitor) is unavailable; the virtual desktop was not shared.",
                    details={"reason": "wgc_monitor_unavailable", "display": display},
                )
            _add_stage(stages, "start_capture", (time.perf_counter() - t0) * 1000)
            try:
                if int(pending.get("hwnd") or 0):
                    approval["stage"] = "migrating_window"
                    self._attach_window_to_session(session, pending, added_by="request", stages=stages)
                else:
                    with self._lock:
                        session.state = "active"
                        session.state_reason = ""
                with self._lock:
                    session.state = "active"
                    session.state_reason = ""
                    self._sessions[session.session_id] = session
                    public = session.public()
            except Exception:
                self._close_wgc(session)
                raise
            return {"status": "approved", "session": public}

    # ------------------------------------------------------------------
    # Release / revoke / detach
    # ------------------------------------------------------------------
    def _restore_session_windows(self, session: VirtualDesktopSession) -> dict[str, Any]:
        self._close_wgc(session)
        if not session.moved_windows:
            session.vdd_restore_status = "restored"
            return {"restored": True, "reason": "not_moved", "expected": False, "windows": []}
        records = [dict(item) for item in session.moved_windows]
        results = restore_window_records(records, restore_fn=restore_window)
        # A window that was closed (by the app/user/AI close_window) no longer needs restoring.
        def _ok(item: dict[str, Any]) -> bool:
            return bool(item.get("restored")) or str(item.get("reason") or "") == "window_lost"

        restored = all(_ok(item) for item in results)
        first_failure = next((item for item in results if not _ok(item)), None)
        reason = str(first_failure.get("reason", "restore_failed")) if first_failure else ""
        session.vdd_restore_status = "restored" if restored else f"failed:{reason or 'restore_failed'}"
        journal = self._journal()
        if restored:
            journal.remove(session.session_id)
            session.moved_windows = []
            session.allowed_windows.clear()
            session.allowed_pids.clear()
            session.root_windows.clear()
        else:
            by_hwnd = {int(item.get("hwnd", 0) or 0): item for item in results}
            updated: list[dict[str, Any]] = []
            for record in records:
                rec = dict(record)
                hwnd = int(rec.get("hwnd", 0) or 0)
                outcome = by_hwnd.get(hwnd, {})
                if not outcome.get("restored"):
                    rec["phase"] = "restore_failed"
                    rec["restore_failure"] = outcome.get("reason", "restore_failed")
                updated.append(rec)
            session.moved_windows = updated
            journal.upsert(self._journal_entry_for_session(session, phase="restore_failed"))
        return {
            "restored": restored,
            "reason": reason,
            "expected": True,
            "result_rect": (first_failure or (results[0] if results else {})).get("result_rect", {}),
            "restore_status": session.vdd_restore_status,
            "windows": [
                {
                    "hwnd": int(item.get("hwnd", 0) or 0),
                    "restored": bool(item.get("restored")),
                    "reason": item.get("reason", ""),
                }
                for item in results
            ],
        }

    def release_session(self, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if session_id is None:
                session = next(iter(self._sessions.values()), None)
            else:
                session = self._sessions.pop(str(session_id), None)
                if session is None:
                    raise WMISError(WINDOW_NOT_SHARED, f"No active virtual desktop session {session_id!r}.")
            if session_id is None and session is not None:
                self._sessions.pop(session.session_id, None)
        if session is None:
            raise WMISError(WINDOW_NOT_SHARED, "No active virtual desktop session.")
        restored = self._restore_session_windows(session)
        return {
            "status": "released",
            "session_id": session.session_id,
            "share_id": session.session_id,
            "restored": restored.get("restored"),
            "restore_status": session.vdd_restore_status,
            "restore_reason": restored.get("reason", ""),
        }

    def revoke(self, session_id: str | None = None) -> dict[str, Any]:
        """User-initiated recall from monitor / local control API."""
        with self._lock:
            if session_id:
                session = self._sessions.pop(str(session_id), None)
                if session is None:
                    raise WMISError(WINDOW_NOT_SHARED, f"No active virtual desktop session {session_id!r}.")
                sessions = [session]
            else:
                sessions = list(self._sessions.values())
                self._sessions.clear()
        results = []
        for session in sessions:
            restored = self._restore_session_windows(session)
            results.append(
                {
                    "session_id": session.session_id,
                    "share_id": session.session_id,
                    "restored": restored.get("restored"),
                    "restore_status": session.vdd_restore_status,
                    "restore_reason": restored.get("reason", ""),
                }
            )
        if session_id:
            return {"status": "revoked", **results[0]}
        return {"status": "revoked", "session_ids": [s.session_id for s in sessions], "restores": results}

    def release_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._pending = None
            self._cancel_pending_timer_locked()
        for session in sessions:
            try:
                self._restore_session_windows(session)
            except Exception:
                continue

    def detach_window(self, window_id: str, session_id: str | None = None) -> dict[str, Any]:
        raw = str(window_id or "").strip()
        if not raw:
            raise ValueError("window_id is required for detach_window")
        hwnd = 0
        if raw.startswith("win-"):
            try:
                hwnd = int(raw.split("-", 1)[1], 16)
            except Exception as exc:
                raise ValueError(f"Invalid window_id: {window_id!r}") from exc
        with self._lock:
            if session_id:
                session = self._sessions.get(str(session_id))
            else:
                session = next(iter(self._sessions.values()), None)
            if session is None:
                raise WMISError(WINDOW_NOT_SHARED, "No active virtual desktop session.")
            target_hwnd = hwnd
            if not target_hwnd:
                for h, meta in session.allowed_windows.items():
                    if str(meta.get("window_id") or "") == raw:
                        target_hwnd = int(h)
                        break
            if not target_hwnd:
                raise WMISError(WINDOW_NOT_FOUND, f"Window {window_id!r} is not attached to the virtual desktop.")
            record = next((item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) == int(target_hwnd)), None)
            if record is not None:
                restored = restore_window(int(target_hwnd), record.get("saved") or {})
                if not restored.get("restored"):
                    raise WMISError(
                        VDD_UNAVAILABLE,
                        f"Could not restore the window to its original placement: {restored.get('reason') or 'restore_failed'}",
                        details=restored,
                    )
                session.moved_windows = [item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) != int(target_hwnd)]
            meta = session.allowed_windows.pop(int(target_hwnd), None)
            session.root_windows.discard(int(target_hwnd))
            pid = int((meta or {}).get("pid") or (api.get_window_pid(int(target_hwnd)) if api.is_window(int(target_hwnd)) else 0))
            if pid and not any(int(m.get("pid") or 0) == pid for m in session.allowed_windows.values()):
                session.allowed_pids.discard(pid)
            session.labels.clear()
            if session.moved_windows:
                self._sync_session_journal(session, phase="placed")
            else:
                self._journal().remove(session.session_id)
            session.state = "active"
            session.state_reason = ""
            public = session.public()
        return {"status": "detached", "session_id": session.session_id, "window_id": window_id, "session": public}

    def active_sessions(self) -> list[VirtualDesktopSession]:
        with self._lock:
            return list(self._sessions.values())

    # ------------------------------------------------------------------
    # Status / evaluation / yield
    # ------------------------------------------------------------------
    def _get_session(self, session_id: str) -> VirtualDesktopSession:
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None:
            raise WMISError(
                WINDOW_NOT_SHARED,
                f"No active virtual desktop session {session_id!r}.",
                hint="Call VirtualDesktop(action='request', scope=...) and wait for user approval first.",
            )
        return session

    def resolve_session_id(self, session_id: str | None = None) -> str:
        if session_id:
            with self._lock:
                if str(session_id) in self._sessions:
                    return str(session_id)
            raise WMISError(WINDOW_NOT_SHARED, f"No active virtual desktop session {session_id!r}.")
        with self._lock:
            sessions = list(self._sessions.values())
        if not sessions:
            raise WMISError(
                WINDOW_NOT_SHARED,
                "No active virtual desktop session.",
                hint="Call VirtualDesktop(action='request', scope='observe'|'interact') and wait for user approval first.",
            )
        return sessions[0].session_id

    @staticmethod
    def _display_rect_tuple(session: VirtualDesktopSession) -> tuple[int, int, int, int] | None:
        rect = session.display_rect_dict()
        if not rect:
            return None
        return (int(rect.get("left", 0)), int(rect.get("top", 0)), int(rect.get("right", 0)), int(rect.get("bottom", 0)))

    @staticmethod
    def _window_intersects_display(rect: Any, display_rect: tuple[int, int, int, int]) -> bool:
        try:
            left = int(rect.left if hasattr(rect, "left") else rect["left"])
            top = int(rect.top if hasattr(rect, "top") else rect["top"])
            right = int(rect.right if hasattr(rect, "right") else rect["right"])
            bottom = int(rect.bottom if hasattr(rect, "bottom") else rect["bottom"])
            if right <= left or bottom <= top:
                return False
            cx = (left + right) // 2
            cy = (top + bottom) // 2
            return display_rect[0] <= cx < display_rect[2] and display_rect[1] <= cy < display_rect[3]
        except Exception:
            return False

    def _is_window_allowed(self, session: VirtualDesktopSession, hwnd: int) -> bool:
        """Whole-virtual-desktop permission: every non-shell window on the VDD is allowed."""
        try:
            return api.get_class_name(hwnd) not in SHELL_WINDOW_CLASSES
        except Exception:
            return False

    def _allowed_display_windows(self, session: VirtualDesktopSession) -> list[dict[str, Any]]:
        display_rect = self._display_rect_tuple(session)
        if display_rect is None:
            return []
        allowed: list[dict[str, Any]] = []
        for hwnd in api.enum_windows():
            try:
                if not api.is_window(hwnd) or not api.is_window_visible(hwnd):
                    continue
                if api.is_iconic(hwnd) or api.is_window_cloaked(hwnd):
                    continue
                cls = api.get_class_name(hwnd)
                if cls in SHELL_WINDOW_CLASSES:
                    continue
                rect = api.get_window_rect(hwnd)
                if rect.width() <= 0 or rect.height() <= 0:
                    continue
                if not self._window_intersects_display(rect, display_rect):
                    continue
                if int(hwnd) not in session.allowed_windows:
                    pid = int(api.get_window_pid(hwnd))
                    title = api.get_window_text(hwnd)
                    with self._lock:
                        session.allowed_windows[int(hwnd)] = {
                            "hwnd": int(hwnd),
                            "window_id": f"win-{int(hwnd):x}",
                            "pid": pid,
                            "class_name": cls,
                            "title": title,
                            "scope": session.scope,
                            "added_by": "virtual_desktop",
                            "moved": any(int(m.get("hwnd", 0) or 0) == int(hwnd) for m in session.moved_windows),
                        }
                        session.root_windows.add(int(hwnd))
                allowed.append(
                    {
                        "hwnd": int(hwnd),
                        "pid": int(api.get_window_pid(hwnd)),
                        "class_name": cls,
                        "title": api.get_window_text(hwnd),
                        "rect": rect.to_dict(),
                    }
                )
            except Exception:
                continue
        return allowed

    def _foreign_display_windows(self, session: VirtualDesktopSession) -> list[int]:
        """Whole-desktop permission: other processes' windows on the VDD are allowed, not foreign."""
        return []

    def _untracked_pid_windows_outside_display(self, session: VirtualDesktopSession) -> list[int]:
        display_rect = self._display_rect_tuple(session)
        if display_rect is None or not session.allowed_pids:
            return []
        outside: list[int] = []
        for hwnd in api.enum_windows():
            try:
                if not api.is_window(hwnd) or not api.is_window_visible(hwnd):
                    continue
                if api.is_iconic(hwnd) or api.is_window_cloaked(hwnd):
                    continue
                if int(api.get_window_pid(hwnd)) not in session.allowed_pids:
                    continue
                cls = api.get_class_name(hwnd)
                if cls in SHELL_WINDOW_CLASSES:
                    continue
                rect = api.get_window_rect(hwnd)
                if rect.width() < 60 or rect.height() < 40:
                    continue
                if self._window_intersects_display(rect, display_rect):
                    continue
                if int(hwnd) in session.baseline_pid_windows:
                    continue
                if int(hwnd) in session.root_windows or int(hwnd) in session.allowed_windows:
                    continue
                if any(int(item.get("hwnd", 0) or 0) == int(hwnd) for item in session.moved_windows):
                    continue
                outside.append(int(hwnd))
            except Exception:
                continue
        return outside

    def _adopt_new_pid_windows(self, session: VirtualDesktopSession) -> list[int]:
        """Move newly opened same-app windows found on a physical display to the shared VDD."""
        display = session.display or {}
        display_rect = self._display_rect_tuple(session)
        if display_rect is None or not display.get("safe") or not session.allowed_pids:
            return []
        failed: list[int] = []
        pending_by_hwnd: dict[int, dict[str, Any]] = {}
        for hwnd in list(api.enum_windows()):
            try:
                if not api.is_window(hwnd) or not api.is_window_visible(hwnd):
                    continue
                if api.is_iconic(hwnd) or api.is_window_cloaked(hwnd):
                    continue
                pid = int(api.get_window_pid(hwnd))
                if pid not in session.allowed_pids:
                    continue
                cls = api.get_class_name(hwnd)
                if cls in SHELL_WINDOW_CLASSES:
                    continue
                rect = api.get_window_rect(hwnd)
                if rect.width() < 60 or rect.height() < 40:
                    continue
                if self._window_intersects_display(rect, display_rect):
                    with self._lock:
                        session.root_windows.add(int(hwnd))
                        if int(hwnd) not in session.allowed_windows:
                            session.allowed_windows[int(hwnd)] = {
                                "hwnd": int(hwnd),
                                "window_id": f"win-{int(hwnd):x}",
                                "pid": pid,
                                "class_name": cls,
                                "title": api.get_window_text(hwnd),
                                "scope": session.scope,
                                "added_by": "same_app",
                                "moved": False,
                            }
                    continue
                if int(hwnd) in session.baseline_pid_windows:
                    continue
                if int(hwnd) in session.root_windows or int(hwnd) in session.adopt_failed:
                    continue
                if any(int(item.get("hwnd", 0) or 0) == int(hwnd) for item in session.moved_windows):
                    continue
                pending_by_hwnd[int(hwnd)] = {
                    "hwnd": int(hwnd),
                    "window_id": f"win-{int(hwnd):x}",
                    "pid": pid,
                    "class_name": cls,
                    "title": api.get_window_text(hwnd),
                    "scope": session.scope,
                }
            except Exception:
                continue
        for hwnd_int, pending in pending_by_hwnd.items():
            try:
                self._attach_window_to_session(session, pending, added_by="auto_adopted")
            except Exception:
                with self._lock:
                    session.adopt_failed.add(hwnd_int)
                    session.moved_windows = [item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) != hwnd_int]
                failed.append(hwnd_int)
        return failed

    def _ensure_migrated_windows_visible(self, session: VirtualDesktopSession) -> None:
        """Restore minimized/hidden migrated windows directly onto the VDD.

        Windows the AI itself explicitly minimized through ``window_action`` are left
        minimized until the AI restores/maximizes/closes them (avoids fighting minimize).
        """
        display = session.display or {}
        if not display:
            return
        for record in list(session.moved_windows):
            if record.get("ai_minimized"):
                continue
            hwnd = int(record.get("hwnd", 0) or 0)
            if not hwnd or not api.is_window(hwnd):
                continue
            try:
                iconic = bool(api.is_iconic(hwnd))
                hidden = not bool(api.is_window_visible(hwnd))
            except Exception:
                continue
            if not (iconic or hidden):
                continue
            try:
                move_window_to_display(hwnd, display, restore_minimized=True)
                record["placed_rect"] = _rect_dict(hwnd)
                with self._lock:
                    meta = session.allowed_windows.get(hwnd)
                    if isinstance(meta, dict):
                        meta["title"] = api.get_window_text(hwnd)
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not re-show migrated window %s on virtual desktop: %s", hwnd, exc)

    def _yield_reasons(self, session: VirtualDesktopSession) -> list[str]:
        reasons: list[str] = []
        try:
            outside = self._untracked_pid_windows_outside_display(session)
            if outside:
                reasons.append("app_window_opened")
        except Exception:
            pass
        return reasons

    def _evaluate(self, session: VirtualDesktopSession) -> list[str]:
        try:
            with self._op_lock:
                self._ensure_migrated_windows_visible(session)
                self._adopt_new_pid_windows(session)
        except Exception:
            pass
        reasons = self._yield_reasons(session)
        with self._lock:
            if reasons:
                session.state, session.state_reason = "yielded", ",".join(reasons)
            else:
                session.state, session.state_reason = "active", ""
        return reasons

    def _require_active(self, session: VirtualDesktopSession, *, mutating: bool) -> None:
        if mutating and session.scope != "interact":
            raise WMISError(
                SHARE_READ_ONLY,
                "This virtual desktop was authorized for observation only.",
                hint="Ask the user to approve VirtualDesktop with scope='interact'.",
            )
        reasons = self._evaluate(session)
        if not reasons:
            return
        if "foreign_window_on_display" in reasons:
            raise WMISError(
                WINDOW_YIELDED,
                "Another process's window is on the shared virtual display; it is never clicked, so AI yields.",
                hint="Close or move the other app's window away from the virtual desktop, then retry.",
                details={"reasons": reasons},
            )
        if "app_window_opened" in reasons:
            raise WMISError(
                WINDOW_YIELDED,
                "An allowed app opened a new window that could not be moved onto the virtual desktop.",
                hint="Call Snapshot(target='vdd') to refresh, or close the extra window on the physical desktop.",
                details={"reasons": reasons},
            )
        raise WMISError(WINDOW_YIELDED, "AI yields to the user.", details={"reasons": reasons})

    def _after_action(self, session: VirtualDesktopSession) -> dict[str, Any]:
        time.sleep(0.12)
        reasons = self._evaluate(session)
        session.last_action_at = time.time()
        if reasons:
            return {"yielded_after": True, "state": session.state, "state_reason": session.state_reason}
        return {"yielded_after": False, "state": session.state, "state_reason": ""}

    def status_snapshot(self) -> dict[str, Any]:
        pending = self.pending_request()
        with self._lock:
            sessions = list(self._sessions.values())
        public_sessions = []
        for session in sessions:
            self._evaluate(session)
            public_sessions.append(session.public())
        with self._lock:
            approval = self._public_approval_locked()
        status: dict[str, Any] = {
            "mode": "virtual-desktop",
            "pending_request": pending,
            "approval": approval,
            "sessions": public_sessions,
            "vdd_mode": self.settings.vdd_mode,
        }
        if self.settings.vdd_mode != "off":
            try:
                status["vdd"] = probe_virtual_display(self.settings)
            except Exception:
                pass
        return status

    def resume_session(self, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            sessions = [s for s in self._sessions.values() if not session_id or s.session_id == session_id]
        if not sessions:
            raise WMISError(WINDOW_NOT_SHARED, f"No active virtual desktop session {session_id!r}.")
        out = []
        for session in sessions:
            reasons = self._evaluate(session)
            out.append({"session_id": session.session_id, "state": session.state, "state_reason": session.state_reason, "reasons": reasons})
        return {"status": "checked", "sessions": out}

    # ------------------------------------------------------------------
    # Capture (whole virtual display WGC only)
    # ------------------------------------------------------------------
    def _capture_geometry(self, session: VirtualDesktopSession) -> tuple[Any, int, int]:
        rect_data = session.display_rect_dict()
        left, top = int(rect_data.get("left", 0)), int(rect_data.get("top", 0))
        right, bottom = int(rect_data.get("right", 0)), int(rect_data.get("bottom", 0))
        w, h = right - left, bottom - top
        if w <= 0 or h <= 0:
            raise WMISError(CAPTURE_UNAVAILABLE, "The shared virtual display has an empty rectangle.")
        return api.RECT(left, top, right, bottom), int(w), int(h)

    def _capture_source_bgr(
        self,
        session: VirtualDesktopSession,
        rect: Any,
        w: int,
        h: int,
    ) -> tuple[Any, Any, str, float | None]:
        wgc = session.wgc_session

        def _frame_from(handle: Any) -> Any:
            if handle is None or getattr(handle, "closed", True) or getattr(handle, "error", None) is not None:
                return None
            try:
                frame = handle.latest_frame(max_age_s=None)
            except Exception:
                return None
            if frame is None or int(getattr(frame, "width", 0)) != w or int(getattr(frame, "height", 0)) != h:
                try:
                    handle.wait_for_frame(0.4)
                    frame = handle.latest_frame(max_age_s=None)
                except Exception:
                    frame = None
            if frame is None or int(getattr(frame, "width", 0)) != w or int(getattr(frame, "height", 0)) != h:
                return None
            return frame

        frame = _frame_from(wgc)
        if frame is None:
            # Try a fresh WGC monitor session once before failing explicitly.
            with self._op_lock:
                self._close_wgc(session)
                if self._start_monitor_wgc(session):
                    frame = _frame_from(session.wgc_session)
            if frame is None:
                raise WMISError(
                    CAPTURE_UNAVAILABLE,
                    "Virtual display capture (WGC monitor) is unavailable; the physical screen is never captured instead.",
                    details={"session_id": session.session_id, "display": session.display or {}},
                )
        with self._lock:
            session.capture_backend = "wgc-monitor"
        return frame.bgr, rect, "wgc-monitor", round(max(0.0, time.time() - frame.timestamp), 3)

    def _capture(self, session: VirtualDesktopSession) -> dict[str, Any]:
        rect, w, h = self._capture_geometry(session)
        t0 = time.perf_counter()
        bgr, image_rect, capture_source, frame_age_s = self._capture_source_bgr(session, rect, w, h)
        if bgr is None:
            raise WMISError(CAPTURE_UNAVAILABLE, "WGC could not capture the virtual display.")
        meta_w, meta_h = int(bgr.shape[1]), int(bgr.shape[0])
        try:
            import cv2

            std = float(bgr.std())
            ok, encoded = cv2.imencode(".png", bgr)
            if not ok:
                raise RuntimeError("PNG encode failed")
            png = encoded.tobytes()
        except Exception as exc:  # noqa: BLE001
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to encode virtual desktop capture: {exc}") from exc
        with self._lock:
            scope = session.scope
            state = session.state
            state_reason = session.state_reason
            display_device = str((session.display or {}).get("device", ""))
            display_rect = dict((session.display or {}).get("rect") or {})
            monitor_index = int(session.vdd_monitor_index or 0)
            approved_by = session.approved_by
        allowed_windows = self._allowed_display_windows(session)
        meta = {
            "source": "shared",
            "route": ROUTE_SHARED_VDD,
            "route_name": _route_name(ROUTE_SHARED_VDD),
            "limitations": list(SHARED_VDD_LIMITATIONS),
            "fallback_reason": "",
            "session_id": session.session_id,
            "share_id": session.session_id,
            "title": "虚拟桌面（整屏共享）",
            "exe": "",
            "pid": 0,
            "scope": scope,
            "state": state,
            "state_reason": state_reason,
            "approved_by": approved_by,
            "rect": image_rect.to_dict(),
            "origin_x": int(image_rect.left),
            "origin_y": int(image_rect.top),
            "width": meta_w,
            "height": meta_h,
            "capture_width": meta_w,
            "capture_height": meta_h,
            "scale": 1.0,
            "uniform": bool(std < 1.0),
            "occluded": False,
            "capture_source": capture_source,
            "capture_backend": capture_source,
            "placement": "virtual",
            "share_mode": "virtual-display",
            "virtual_display": True,
            "display_device": display_device,
            "display_rect": display_rect,
            "monitor_index": monitor_index,
            "allowed_windows": allowed_windows,
            "allowed_pids": sorted(int(p) for p in session.allowed_pids),
            "frame_age_ms": None if frame_age_s is None else round(frame_age_s * 1000, 1),
            "capture_ms": round((time.perf_counter() - t0) * 1000, 1),
            "captured_at": time.time(),
            "windows": [],
        }
        return {"meta": meta, "data": png}

    def preview_raw(
        self,
        session_id: str,
        *,
        max_width: int | None = None,
        max_height: int | None = None,
    ) -> dict[str, Any]:
        session = self._get_session(session_id)
        self._evaluate(session)
        rect, w, h = self._capture_geometry(session)
        try:
            import cv2

            bgr, image_rect, capture_source, frame_age_s = self._capture_source_bgr(session, rect, w, h)
            if bgr is None:
                raise RuntimeError("WGC could not capture the virtual display")
            meta_w, meta_h = int(bgr.shape[1]), int(bgr.shape[0])
            box_w = max(1, int(max_width) if max_width else meta_w)
            box_h = max(1, int(max_height) if max_height else meta_h)
            scale = min(box_w / float(meta_w), box_h / float(meta_h), 1.0)
            pw = max(1, int(round(meta_w * scale)))
            ph = max(1, int(round(meta_h * scale)))
            if (pw, ph) != (meta_w, meta_h):
                bgr = cv2.resize(bgr, (pw, ph), interpolation=cv2.INTER_AREA)
        except WMISError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to prepare virtual desktop preview frame: {exc}") from exc
        with self._lock:
            scope = session.scope
            state = session.state
            state_reason = session.state_reason
            pointer = dict(session.pointer)
            display_device = str((session.display or {}).get("device", ""))
            display_rect = dict((session.display or {}).get("rect") or {})
            monitor_index = int(session.vdd_monitor_index or 0)
            approved_by = session.approved_by
        allowed_windows = self._allowed_display_windows(session)
        preview_meta = {
            "source": "shared",
            "route": ROUTE_SHARED_VDD,
            "route_name": _route_name(ROUTE_SHARED_VDD),
            "limitations": list(SHARED_VDD_LIMITATIONS),
            "fallback_reason": "",
            "session_id": session.session_id,
            "share_id": session.session_id,
            "title": "虚拟桌面（整屏共享）",
            "exe": "",
            "pid": 0,
            "scope": scope,
            "state": state,
            "state_reason": state_reason,
            "approved_by": approved_by,
            "rect": image_rect.to_dict(),
            "origin_x": int(image_rect.left),
            "origin_y": int(image_rect.top),
            "width": meta_w,
            "height": meta_h,
            "capture_width": meta_w,
            "capture_height": meta_h,
            "preview_width": pw,
            "preview_height": ph,
            "scale": round(pw / float(meta_w), 5),
            "fullscreen": False,
            "pointer": pointer,
            "occluded": False,
            "capture_source": capture_source,
            "capture_backend": capture_source,
            "placement": "virtual",
            "share_mode": "virtual-display",
            "virtual_display": True,
            "display_device": display_device,
            "display_rect": display_rect,
            "monitor_index": monitor_index,
            "allowed_windows": allowed_windows,
            "frame_age_ms": None if frame_age_s is None else round(frame_age_s * 1000, 1),
            "captured_at": time.time(),
            "windows": [],
            "degraded_windows": [],
        }
        return {"meta": preview_meta, "bgr": bgr}

    def preview_jpeg(
        self,
        session_id: str,
        *,
        max_width: int | None = None,
        max_height: int | None = None,
        quality: int = 70,
    ) -> dict[str, Any]:
        try:
            import cv2
        except Exception as exc:  # noqa: BLE001
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to encode virtual desktop preview frame: {exc}") from exc
        raw = self.preview_raw(session_id, max_width=max_width, max_height=max_height)
        try:
            ok, encoded = cv2.imencode(
                ".jpg",
                raw["bgr"],
                [int(cv2.IMWRITE_JPEG_QUALITY), int(max(30, min(95, quality)))],
            )
            if not ok:
                raise RuntimeError("JPEG encode failed")
            jpeg = encoded.tobytes()
        except Exception as exc:  # noqa: BLE001
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to encode virtual desktop preview frame: {exc}") from exc
        return {"meta": raw["meta"], "data": jpeg}

    @staticmethod
    def _allowed_windows_lines(meta: dict[str, Any]) -> list[str]:
        windows = meta.get("allowed_windows") or []
        if not windows:
            return ["Allowed windows on virtual display: (none)"]
        lines = ["Allowed windows on virtual display (z-order, top first):"]
        for win in windows:
            try:
                hwnd = int(win.get("hwnd") or 0)
            except Exception:
                hwnd = 0
            lines.append(
                f"- hwnd={hwnd:#x} pid={win.get('pid')} class={win.get('class_name')!r} "
                f"title={win.get('title')!r} rect={win.get('rect')}"
            )
        return lines

    def screenshot(self, session_id: str) -> dict[str, Any]:
        with self._op_lock:
            session = self._get_session(session_id)
            self._evaluate(session)
            result = self._capture(session)
            meta = result["meta"]
            display = session.display or {}
            lines = [
                "Virtual Desktop Screenshot (Route 3, VDD whole-display, user-owned; read-only)",
                f"Route: {meta.get('route_name')} — capture={meta.get('capture_backend')}",
                f"Session: {session.session_id}  Scope: {session.scope}  State: {session.state}"
                + (f" [{session.state_reason}]" if session.state_reason else "")
                + f"  Approved by: {session.approved_by}",
                f"Screenshot Size: {meta['width']}x{meta['height']}  Origin: ({meta['origin_x']},{meta['origin_y']}) — image pixel (0, 0) is screen coordinate ({meta['origin_x']},{meta['origin_y']}).",
                f"Rect: {meta['rect']}",
                f"Shared virtual display: {meta.get('display_device', '')} — whole-screen share (share_mode=virtual-display, capture={meta.get('capture_source')}, monitor_index={meta.get('monitor_index')})",
                *self._allowed_windows_lines(meta),
                FULL_DISPLAY_INPUT_NOTE,
            ]
            if not meta.get("allowed_windows"):
                lines.append("Virtual desktop is empty (no allowed windows on the display); observation still works.")
            if meta.get("uniform"):
                lines.append("Capture warning: the captured bitmap is uniform (the display may still be initializing).")
            return {"meta": meta, "data": result["data"], "text": "\n".join(lines)}

    # ------------------------------------------------------------------
    # Snapshot (full-display capture + merged read-only UIA)
    # ------------------------------------------------------------------
    def _uia_worker(self) -> _UiaWorker:
        with self._lock:
            if self._uia is None:
                self._uia = _UiaWorker()
            return self._uia

    def _snapshot_uia_full_display(self, session: VirtualDesktopSession, meta: dict[str, Any]) -> dict[str, Any]:
        elements: list[dict[str, Any]] = []
        scrollables: list[dict[str, Any]] = []
        texts: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        total_nodes = 0
        truncated = False
        timed_out = False
        budget = 400
        allowed = list(meta.get("allowed_windows") or [])
        for win in allowed:
            if budget <= 0:
                truncated = True
                break
            w_hwnd = int(win.get("hwnd") or 0)
            if not w_hwnd:
                continue
            try:
                client_rect = _client_screen_rect(w_hwnd)
            except Exception:
                continue
            w_title = str(win.get("title") or win.get("class_name") or f"hwnd {w_hwnd:#x}")
            node_prefix = f"{session.session_id}-{w_hwnd:x}"
            try:
                state = self._uia_worker().call(
                    lambda auto, mod, h=w_hwnd, wid=node_prefix, title=w_title, cr=client_rect, nodes=budget: _snapshot_walk(
                        auto,
                        mod,
                        hwnd=h,
                        share_id=wid,
                        window_title=title,
                        client_rect=cr,
                        max_nodes=nodes,
                        timeout_s=self.settings.shared_uia_timeout,
                    ),
                    timeout=self.settings.shared_uia_timeout + 2.0,
                )
            except Exception as exc:  # noqa: BLE001
                failed.append({"share_id": session.session_id, "hwnd": w_hwnd, "reason": str(exc)})
                continue
            elements.extend(state.get("elements") or [])
            scrollables.extend(state.get("scrollables") or [])
            texts.extend(state.get("texts") or [])
            failed.extend(state.get("failed_windows") or [])
            total_nodes += int(state.get("nodes_visited") or 0)
            budget = max(0, 400 - total_nodes)
            truncated = truncated or bool(state.get("truncated"))
            timed_out = timed_out or bool(state.get("timed_out"))
        return {
            "windows": [],
            "elements": elements,
            "scrollables": scrollables,
            "texts": texts,
            "failed_windows": failed,
            "nodes_visited": total_nodes,
            "truncated": truncated,
            "timed_out": timed_out,
        }

    def snapshot(self, session_id: str, *, use_annotation: bool = True) -> dict[str, Any]:
        from windows_mcp_isolated.compat.snapshot_format import annotate_and_label

        with self._op_lock:
            session = self._get_session(session_id)
            self._evaluate(session)
            captured = self._capture(session)
            meta = dict(captured["meta"])
            uia_state = self._snapshot_uia_full_display(session, meta)
            meta["failed_windows"] = uia_state.get("failed_windows") or []
            png_out, labels, _text = annotate_and_label(
                png_bytes=captured["data"],
                meta=meta,
                uia_state=uia_state,
                use_annotation=bool(use_annotation),
            )
            with self._lock:
                session.labels = dict(labels)
                session.uia_interactive = len(labels)
            self._evaluate(session)
            with self._lock:
                state = session.state
                state_reason = session.state_reason
            lines = [
                "Virtual Desktop Snapshot (Route 3, VDD whole-display, user-owned; read-only)",
                f"Route: {meta.get('route_name')} — capture={meta.get('capture_backend')}",
                f"Session: {session.session_id}  Scope: {session.scope}  State: {state}"
                + (f" [{state_reason}]" if state_reason else "")
                + f"  Approved by: {session.approved_by}",
                f"Screenshot Size: {meta['width']}x{meta['height']}  Origin: ({meta['origin_x']},{meta['origin_y']}) — image pixel (0, 0) is screen coordinate ({meta['origin_x']},{meta['origin_y']}); use those screen coordinates with target='vdd'.",
                f"Shared virtual display: {meta.get('display_device', '')} — whole-screen share (share_mode=virtual-display, capture={meta.get('capture_backend')}, monitor_index={meta.get('monitor_index')})",
                "Client areas: per-window client areas only are annotated; title bars / window buttons are excluded.",
                *self._allowed_windows_lines(meta),
                "",
            ]
            if labels:
                lines.append("Interactive / Scrollable Elements (label -> target):")
                for index in sorted(labels):
                    item = labels[index]
                    center = (item.get("x"), item.get("y"))
                    rect = item.get("rect") or {}
                    lines.append(
                        f"[{index}] {item.get('control_type')} name={item.get('name')!r} center={center} "
                        f"rect=({rect.get('left')},{rect.get('top')},{rect.get('right')},{rect.get('bottom')}) enabled={item.get('enabled')}"
                    )
            else:
                lines.append("Interactive / Scrollable Elements: (none found)")
            texts = []
            seen: set[str] = set()
            for item in uia_state.get("texts") or []:
                value = item.get("text")
                if value and value not in seen:
                    seen.add(value)
                    texts.append(value)
            if texts:
                lines.append("")
                lines.append("Text Summary: " + " | ".join(texts[:60]))
            if not labels:
                lines.append("")
                lines.append(
                    "Capability note: no interactive UIA elements were found (custom-drawn UI such as Qt/WeChat or "
                    "Chromium menu popups). Full-screen capture still shows every allowed window; use screen "
                    "coordinates from the image for custom-drawn popups/menus."
                )
            if uia_state.get("truncated"):
                lines.append("Note: UI tree was truncated by the node budget; call Snapshot again.")
            if uia_state.get("timed_out"):
                lines.append("Note: UI tree collection timed out; results may be incomplete.")
            lines.append("")
            lines.append(FULL_DISPLAY_INPUT_NOTE)
            return {
                "meta": meta,
                "data": png_out,
                "text": "\n".join(lines),
                "labels": dict(labels),
                "uia_interactive": len(labels),
            }

    # ------------------------------------------------------------------
    # Input (posted messages only, z-order routed on the virtual display)
    # ------------------------------------------------------------------
    def _resolve_window_on_desktop(self, session: VirtualDesktopSession, window_id: str) -> int:
        raw = str(window_id or "").strip()
        if not raw:
            raise ValueError("window_id is required")
        hwnd = 0
        if raw.startswith("win-"):
            try:
                hwnd = int(raw.split("-", 1)[1], 16)
            except Exception as exc:
                raise ValueError(f"Invalid window_id: {window_id!r}") from exc
        if not hwnd:
            for h, meta in session.allowed_windows.items():
                if str(meta.get("window_id") or "") == raw:
                    hwnd = int(h)
                    break
        if not hwnd or not api.is_window(hwnd):
            raise WMISError(WINDOW_NOT_FOUND, f"Window {window_id!r} was not found on the virtual desktop.")
        if hwnd not in session.allowed_windows and not any(int(item.get("hwnd", 0) or 0) == hwnd for item in session.moved_windows):
            # Allow a visible non-shell window currently sitting on the virtual display.
            display_rect = self._display_rect_tuple(session)
            try:
                cls = api.get_class_name(hwnd)
                rect = api.get_window_rect(hwnd)
                on_display = bool(display_rect and self._window_intersects_display(rect, display_rect) and cls not in SHELL_WINDOW_CLASSES)
            except Exception:
                on_display = False
            if not on_display:
                raise WMISError(WINDOW_NOT_FOUND, f"Window {window_id!r} is not on the virtual desktop.")
        return int(hwnd)

    def window_action(self, session_id: str | None, action: str, window_id: str) -> dict[str, Any]:
        """Window-level operations for windows on the authorized virtual desktop.

        Actions: minimize_window, maximize_window, restore_window, close_window.
        Implemented with posted WM_SYSCOMMAND / WM_CLOSE (no physical input, no activation).
        """
        if action not in {"minimize_window", "maximize_window", "restore_window", "close_window"}:
            raise ValueError(f"Unsupported window action: {action!r}")
        with self._op_lock:
            sid = self.resolve_session_id(session_id)
            session = self._get_session(sid)
            self._require_active(session, mutating=True)
            hwnd = self._resolve_window_on_desktop(session, window_id)
            record = next((item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) == hwnd), None)
            if action == "minimize_window":
                ok = api.post_message(hwnd, api.WM_SYSCOMMAND, 0xF020, 0)  # SC_MINIMIZE
                if record is not None:
                    record["ai_minimized"] = True
                note = "Posted WM_SYSCOMMAND SC_MINIMIZE to the window on the virtual desktop."
            elif action == "maximize_window":
                if record is not None:
                    record.pop("ai_minimized", None)
                ok = api.post_message(hwnd, api.WM_SYSCOMMAND, 0xF030, 0)  # SC_MAXIMIZE
                note = "Posted WM_SYSCOMMAND SC_MAXIMIZE to the window on the virtual desktop."
            elif action == "restore_window":
                if record is not None:
                    record.pop("ai_minimized", None)
                ok = api.post_message(hwnd, api.WM_SYSCOMMAND, 0xF120, 0)  # SC_RESTORE
                note = "Posted WM_SYSCOMMAND SC_RESTORE to the window on the virtual desktop."
            else:
                ok = api.post_message(hwnd, api.WM_CLOSE, 0, 0)
                note = "Posted WM_CLOSE to the window on the virtual desktop; the app may prompt or ignore it."
            time.sleep(0.25 if action == "close_window" else 0.12)
            if action == "close_window" and not api.is_window(hwnd):
                # The window closed: nothing to restore later, drop it from this session's records.
                with self._lock:
                    session.moved_windows = [item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) != hwnd]
                    session.allowed_windows.pop(hwnd, None)
                    session.root_windows.discard(hwnd)
                    pid = None
                    if not any(int(m.get("hwnd", 0) or 0) == hwnd for m in session.moved_windows):
                        remaining_pids = {int(meta.get("pid") or 0) for meta in session.allowed_windows.values()}
                        session.allowed_pids &= remaining_pids
                    if session.moved_windows:
                        self._sync_session_journal(session, phase="placed")
                    else:
                        self._journal().remove(session.session_id)
            after = self._after_action(session)
            with self._lock:
                public = session.public()
            return {
                "ok": bool(ok),
                "method": "win32_post_message",
                "action": action,
                "window_id": window_id,
                "hwnd": hwnd,
                "note": note,
                "session_id": session.session_id,
                "session": public,
                **after,
            }

    def resolve_label(self, session_id: str, label: int) -> dict[str, Any]:
        session = self._get_session(session_id)
        with self._lock:
            entry = session.labels.get(int(label))
        if entry is None:
            raise WMISError(LABEL_NOT_FOUND, f"Label {label} was not found in the last Snapshot of virtual desktop {session_id!r}.")
        return dict(entry)

    def _target_at(self, session: VirtualDesktopSession, x: int, y: int, *, require_client: bool = True) -> int:
        display_rect = self._display_rect_tuple(session)
        if display_rect is None:
            raise WMISError(UNSUPPORTED_INTERACTION, "The shared virtual display is no longer available.")
        if not _point_in_rect(int(x), int(y), display_rect):
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "The point is outside the shared virtual display.",
                details={"display_rect": display_rect, "point": [int(x), int(y)]},
            )
        hit = 0
        for candidate in api.enum_windows():
            try:
                if not api.is_window(candidate) or not api.is_window_visible(candidate):
                    continue
                if api.is_iconic(candidate) or api.is_window_cloaked(candidate):
                    continue
                rect = api.get_window_rect(candidate)
                if not _point_in_rect(int(x), int(y), (rect.left, rect.top, rect.right, rect.bottom)):
                    continue
                if not self._window_intersects_display(rect, display_rect):
                    continue
                cls = api.get_class_name(candidate)
                if cls in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}:
                    hit = 0
                    break
                hit = int(candidate)
                break
            except Exception:
                continue
        if not hit:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "No allowed window is under the point on the shared virtual display (blank area or taskbar).",
                details={"point": [int(x), int(y)]},
            )
        if require_client:
            client = _client_screen_rect(hit)
            if not _point_in_rect(int(x), int(y), client):
                raise WMISError(
                    UNSUPPORTED_INTERACTION,
                    "Virtual desktop actions only target client areas; title bar and window buttons stay under the user's control.",
                    details={"hwnd": hit, "client_rect": list(client)},
                )
        current = hit
        for _ in range(10):
            try:
                child = _child_at_point(current, int(x), int(y))
            except Exception:
                child = 0
            if not child or child == current or not api.is_window(child):
                break
            current = child
        return current

    @staticmethod
    def _mouse_lparam(x: int, y: int) -> int:
        return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)

    def _update_pointer(
        self,
        session: VirtualDesktopSession,
        x: int,
        y: int,
        *,
        action: str,
        down: bool = False,
        press: bool = False,
    ) -> None:
        with self._lock:
            pointer = session.pointer
            pointer["visible"] = True
            pointer["x"] = int(x)
            pointer["y"] = int(y)
            pointer["down"] = bool(down)
            pointer["action"] = str(action)
            pointer["source"] = "vdd"
            pointer["seq"] = int(pointer.get("seq") or 0) + 1
            if press:
                pointer["press_seq"] = int(pointer.get("press_seq") or 0) + 1
                pointer["press_ts"] = time.time()

    def click(self, session_id: str, x: int, y: int, *, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        if button not in {"left", "right", "middle"}:
            raise ValueError("button must be 'left', 'right' or 'middle'")
        if clicks < 0:
            raise ValueError("clicks must be 0 or more")
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            target = self._target_at(session, int(x), int(y))
            self._update_pointer(session, int(x), int(y), action="click", down=clicks > 0, press=clicks > 0)
            cx, cy = api.screen_to_client(target, int(x), int(y))
            lp = self._mouse_lparam(cx, cy)
            api.post_message(target, api.WM_MOUSEMOVE, 0, lp)
            if clicks > 0:
                if button == "left":
                    down, up, dbl, mk = api.WM_LBUTTONDOWN, api.WM_LBUTTONUP, api.WM_LBUTTONDBLCLK, api.MK_LBUTTON
                elif button == "right":
                    down, up, dbl, mk = api.WM_RBUTTONDOWN, api.WM_RBUTTONUP, api.WM_RBUTTONDBLCLK, api.MK_RBUTTON
                else:
                    down, up, dbl, mk = api.WM_MBUTTONDOWN, api.WM_MBUTTONUP, api.WM_MBUTTONDBLCLK, api.MK_MBUTTON
                for index in range(clicks):
                    api.post_message(target, down, mk, lp)
                    api.post_message(target, up, 0, lp)
                    if clicks > 1 and index < clicks - 1:
                        api.post_message(target, dbl, mk, lp)
                    if clicks > 1:
                        time.sleep(0.05)
            self._update_pointer(session, int(x), int(y), action="click", down=False, press=False)
            after = self._after_action(session)
            result: dict[str, Any] = {
                "ok": True,
                "method": "win32_post_message",
                "verified": "unverified",
                "session_id": session.session_id,
                "share_id": session.session_id,
                "screen_point": [int(x), int(y)],
                **after,
            }
            if after.get("yielded_after"):
                if "app_window_opened" in str(after.get("state_reason") or ""):
                    result["note"] = "The app opened a new window that could not be migrated to the virtual desktop; AI now yields. Call Snapshot(target='vdd') to refresh."
                else:
                    result["note"] = "AI now yields on the virtual desktop; inspect the state reason and Snapshot again."
            else:
                result["note"] = "Posted message to the allowed window on the virtual desktop; the physical cursor/keyboard were not touched. Verify with a fresh Snapshot(target='vdd')."
            return result

    def type_text(
        self,
        session_id: str,
        x: int,
        y: int,
        text: str,
        *,
        clear: bool = False,
        caret_position: str = "idle",
        press_enter: bool = False,
    ) -> dict[str, Any]:
        if caret_position not in {"start", "idle", "end"}:
            raise ValueError("caret_position must be 'start', 'idle' or 'end'")
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            self._update_pointer(session, int(x), int(y), action="type", down=False, press=False)
            target = self._target_at(session, int(x), int(y))
            cls = api.get_class_name(target)
            lower = cls.lower()
            is_edit = lower in {"edit", "richedit20w", "richedit50w"} or lower.startswith("richedit")
            verified = "unverifiable"
            note = ""
            if is_edit:
                current = api.get_control_text(target, timeout_ms=800)
                if current is None:
                    raise WMISError(UNSUPPORTED_INTERACTION, "Could not read the shared text control's current value.")
                if clear:
                    new_value = str(text)
                elif caret_position == "start":
                    new_value = str(text) + current
                else:
                    new_value = current + str(text)
                if not api.set_control_text(target, new_value, timeout_ms=1000):
                    raise WMISError(UNSUPPORTED_INTERACTION, "WM_SETTEXT was rejected by the shared text control.")
                readback = api.get_control_text(target, timeout_ms=800)
                if readback == new_value:
                    verified = "readback"
                else:
                    note = "Read-back after WM_SETTEXT did not match the requested text."
            else:
                if clear:
                    raise WMISError(UNSUPPORTED_INTERACTION, "clear=True requires a standard text control that supports WM_GETTEXT/WM_SETTEXT.")
                data = str(text).encode("utf-16-le", errors="surrogatepass")
                for i in range(0, len(data), 2):
                    unit = int.from_bytes(data[i : i + 2], "little")
                    api.post_message(target, api.WM_CHAR, unit, 1)
                note = "Non-text control: posted WM_CHAR to the control under the point; result is unverified and may be ignored by custom-drawn UI."
            if press_enter:
                api.post_message(target, api.WM_KEYDOWN, api.VK_RETURN, 1)
                api.post_message(target, api.WM_KEYUP, api.VK_RETURN, 0xC0000001)
            after = self._after_action(session)
            result: dict[str, Any] = {
                "ok": True,
                "method": "wm_settext" if is_edit else "post_wm_char",
                "verified": verified,
                "session_id": session.session_id,
                "share_id": session.session_id,
                "target_class": cls,
                **after,
            }
            if note:
                result["note"] = note
            if after.get("yielded_after"):
                tail = " AI now yields; inspect the state reason and Snapshot again."
                result["note"] = (result.get("note", "") + tail).strip()
            return result

    def scroll(self, session_id: str, x: int, y: int, *, horizontal: bool = False, delta: int = -120) -> dict[str, Any]:
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            self._update_pointer(session, int(x), int(y), action="scroll", down=False, press=False)
            target = self._target_at(session, int(x), int(y))
            lparam = self._mouse_lparam(int(x), int(y))
            wparam = (int(delta) & 0xFFFF) << 16
            msg = api.WM_MOUSEHWHEEL if horizontal else api.WM_MOUSEWHEEL
            ok = api.post_message(target, msg, wparam, lparam)
            after = self._after_action(session)
            return {
                "ok": bool(ok),
                "method": "post_wm_mousewheel",
                "verified": "unverified",
                "session_id": session.session_id,
                "share_id": session.session_id,
                "target_class": api.get_class_name(target),
                **after,
            }

    @staticmethod
    def describe_click_result(result: dict[str, Any]) -> str:
        state = result.get("state") or "active"
        verified = result.get("verified", "unverified")
        text = (
            f"Posted {result.get('method')} to virtual desktop session {result.get('session_id') or result.get('share_id')} at "
            f"screen point {result.get('screen_point')} (state: {state}; result: {verified})."
        )
        if result.get("note"):
            text += f" {result['note']}"
        return text
