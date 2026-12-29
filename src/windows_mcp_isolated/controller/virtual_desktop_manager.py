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

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller import vdd_keyboard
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
    INPUT_NOT_VERIFIED,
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

# Low-frequency preview maintenance (auto-adopt/re-show windows, refresh metadata).
PREVIEW_MAINTENANCE_INTERVAL_S = 0.5


def _route_name(route: str) -> str:
    return ROUTE_NAMES.get(route, ROUTE_NAMES[ROUTE_SHARED_VDD])


def normalize_window_ids(window_id: Any = None, window_ids: Any = None) -> list[str]:
    """Normalize legacy ``window_id`` and new ``window_ids`` into a deduplicated list.

    Passing both forms at once is rejected.  ``window_ids`` accepts a list/tuple of
    strings or a JSON-encoded list string (MCP clients occasionally send JSON text).
    """
    single = str(window_id).strip() if window_id is not None else ""
    if window_ids is not None and single:
        raise ValueError("Provide either window_id or window_ids, not both.")
    if window_ids is None:
        return [single] if single else []
    items: Any = window_ids
    if isinstance(items, str):
        text = items.strip()
        if not text:
            raise ValueError("window_ids must not be empty.")
        try:
            items = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("window_ids must be a JSON list of window_id strings.") from exc
    if not isinstance(items, (list, tuple)):
        raise ValueError("window_ids must be a list of window_id strings.")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("window_ids must contain only window_id strings.")
        wid = item.strip()
        if not wid:
            raise ValueError("window_ids must not contain empty window_id values.")
        if wid not in seen:
            seen.add(wid)
            out.append(wid)
    if not out:
        raise ValueError("window_ids must not be empty.")
    return out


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
    # Preview hot-path caches (refreshed at low frequency by preview_raw).
    preview_allowed_windows: list[dict[str, Any]] = field(default_factory=list)
    preview_last_eval_at: float = 0.0
    preview_meta_at: float = 0.0
    root_windows: set[int] = field(default_factory=set)
    baseline_pid_windows: set[int] = field(default_factory=set)
    moved_windows: list[dict[str, Any]] = field(default_factory=list)
    launched_windows: list[dict[str, Any]] = field(default_factory=list)
    launched_pids: set[int] = field(default_factory=set)
    launched_jobs: list[dict[str, Any]] = field(default_factory=list)
    adopt_failed: set[int] = field(default_factory=set)
    user_returned_hwnds: set[int] = field(default_factory=set)
    focus_hwnd: int = 0
    pressed_keys: set[str] = field(default_factory=set)
    clipboard_text: str = ""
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
                    "window_id": str(item.get("window_id") or f"win-{int(item.get('hwnd', 0) or 0):x}"),
                    "pid": int(item.get("pid") or 0),
                    "class_name": str(item.get("class_name") or ""),
                    "title": str(item.get("title") or ""),
                    "added_by": str(item.get("added_by") or ""),
                    "auto_adopted": bool(item.get("auto_adopted", False)),
                }
                for item in self.moved_windows
            ],
            "returned_windows": sorted(int(hwnd) for hwnd in self.user_returned_hwnds),
            "returned_window_ids": sorted(f"win-{int(hwnd):x}" for hwnd in self.user_returned_hwnds),
            "launched_windows": [dict(item) for item in self.launched_windows],
            "launched_pids": sorted(int(pid) for pid in self.launched_pids),
            "pressed_keys": sorted(str(key) for key in self.pressed_keys),
            "clipboard_length": len(self.clipboard_text),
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
        try:
            initial_fps = float(settings.preview_fps)
        except (TypeError, ValueError):
            initial_fps = 10.0
        self._preview_fps = max(1.0, min(30.0, initial_fps))
        self._preview_error_log_at = 0.0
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

    def has_unreleased_work(self) -> bool:
        """True when a pending/approving request or any session (incl. restore_failed) remains."""
        with self._lock:
            if self._pending is not None:
                return True
            if any(record.get("state") == "approving" for record in self._approvals_active.values()):
                return True
            return bool(self._sessions)

    def journal_restore_failures(self) -> list[str]:
        """Session ids whose journal entries still contain unresolved window restore failures."""
        entries = self._journal().load()
        failed: list[str] = []
        for entry in entries:
            session_id = str(entry.get("session_id") or entry.get("share_id") or "?")
            bad = bool(entry.get("reconcile_failure")) or str(entry.get("phase") or "") == "restore_failed"
            if not bad:
                for record in VddJournal.window_records(entry):
                    if (
                        record.get("reconcile_failure")
                        or record.get("restore_failure")
                        or str(record.get("phase") or "") == "restore_failed"
                    ):
                        bad = True
                        break
            if bad:
                failed.append(session_id)
        return failed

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
        window_ids: Any = None,
    ) -> dict[str, Any]:
        scope = (scope or "observe").strip().lower()
        if scope not in {"observe", "interact"}:
            raise ValueError("scope must be 'observe' or 'interact'")
        ids = normalize_window_ids(window_id, window_ids)
        batch = window_ids is not None
        with self._lock:
            existing = next(iter(self._sessions.values()), None)
        if existing is not None:
            if ids:
                if batch:
                    return self.attach_window(window_ids=ids, scope=scope, reason=reason)
                return self.attach_window(ids[0], scope=scope, reason=reason)
            return {"status": "already_active", "session": existing.public()}
        probe, display, monitor_index = self._preflight_display()
        # Validate every candidate before creating any pending state (all-or-nothing).
        candidates = [self._candidate(wid) for wid in ids]
        first = candidates[0] if candidates else None
        countdown = max(0.0, float(self.settings.shared_consent_countdown_seconds))
        with self._lock:
            self._request_counter += 1
            now_mono = time.monotonic()
            now_wall = time.time()
            request: dict[str, Any] = {
                "id": self._request_counter,
                "kind": "virtual_desktop",
                "scope": scope,
                "window_id": first["window_id"] if first else "",
                "hwnd": int(first["hwnd"]) if first else 0,
                "pid": int(first["pid"]) if first else 0,
                "exe": first["exe"] if first else "",
                "title": first["title"] if first else "",
                "class_name": first["class_name"] if first else "",
                "windows": [
                    {
                        "window_id": str(c.get("window_id") or ""),
                        "hwnd": int(c.get("hwnd") or 0),
                        "pid": int(c.get("pid") or 0),
                        "exe": str(c.get("exe") or ""),
                        "title": str(c.get("title") or ""),
                        "class_name": str(c.get("class_name") or ""),
                    }
                    for c in candidates
                ],
                "window_count": len(candidates),
                "_batch": bool(batch),
                "route": ROUTE_SHARED_VDD,
                "route_name": _route_name(ROUTE_SHARED_VDD),
                "share_mode": "virtual-display",
                "display_device": str(display.get("device", "")),
                "display_rect": dict(display.get("rect") or {}),
                "monitor_index": int(monitor_index),
                "will_move_window": bool(candidates),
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
                "any specified window(s) are moved onto it and restored on release/revoke."
            ),
        }

    def attach_window(
        self,
        window_id: str | None = None,
        *,
        window_ids: Any = None,
        scope: str = "observe",
        reason: str = "",
    ) -> dict[str, Any]:
        """Attach one window (legacy ``window_id``) or several windows (``window_ids``).

        Single-window calls keep the historical response shape.  ``window_ids`` returns
        a per-window ``windows`` result list and continues with the remaining windows
        when one fails (individual failures never roll back already-attached windows).
        """
        scope = (scope or "observe").strip().lower()
        if scope not in {"observe", "interact"}:
            raise ValueError("scope must be 'observe' or 'interact'")
        if window_ids is None:
            single = str(window_id or "").strip()
            if not single:
                raise ValueError("window_id is required for attach_window")
            return self._attach_single_window(single, scope=scope, reason=reason)
        ids = normalize_window_ids(window_id, window_ids)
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
            results: list[dict[str, Any]] = []
            for wid in ids:
                try:
                    res = self._attach_single_window(wid, scope=scope, reason=reason)
                    if res.get("status") == "already_allowed":
                        with self._lock:
                            hwnd = self._window_id_to_hwnd_locked(session, wid)
                        results.append({"window_id": wid, "hwnd": hwnd, "ok": True, "status": "already_allowed", "error": "", "code": ""})
                    else:
                        results.append(
                            {
                                "window_id": wid,
                                "hwnd": int(res.get("hwnd") or 0),
                                "ok": True,
                                "status": "approved",
                                "error": "",
                                "code": "",
                                "duration_ms": res.get("duration_ms"),
                                "stages": res.get("stages") or {},
                            }
                        )
                except WMISError as exc:
                    results.append(
                        {
                            "window_id": wid,
                            "hwnd": int((exc.details or {}).get("hwnd") or 0),
                            "ok": False,
                            "status": "failed",
                            "error": str(exc),
                            "code": exc.code,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    results.append({"window_id": wid, "hwnd": 0, "ok": False, "status": "failed", "error": str(exc), "code": "ERROR"})
            with self._lock:
                session = next(iter(self._sessions.values()), None)
                public = session.public() if session is not None else {}
                session_id = session.session_id if session is not None else ""
            attached_count = sum(1 for item in results if item.get("status") == "approved")
            already_count = sum(1 for item in results if item.get("status") == "already_allowed")
            failed_count = sum(1 for item in results if not item.get("ok"))
            if failed_count == 0:
                status = "approved" if attached_count else "already_allowed"
            elif attached_count or already_count:
                status = "partial"
            else:
                status = "failed"
            return {
                "status": status,
                "ok": failed_count == 0,
                "attached": attached_count > 0,
                "attached_count": attached_count,
                "already_allowed_count": already_count,
                "failed_count": failed_count,
                "session_id": session_id,
                "session": public,
                "windows": results,
                "scope": scope,
                "reason": str(reason or ""),
            }

    def _attach_single_window(self, window_id: str, *, scope: str = "observe", reason: str = "") -> dict[str, Any]:
        """Immediately migrate/authorize one user window inside the approved VDD session."""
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
                return {"status": "already_allowed", "hwnd": hwnd, "session": session.public()}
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

    def _window_id_to_hwnd_locked(self, session: VirtualDesktopSession, window_id: str) -> int:
        raw = str(window_id or "").strip()
        for hwnd, meta in session.allowed_windows.items():
            if str(meta.get("window_id") or "") == raw:
                return int(hwnd)
        if raw.startswith("win-"):
            try:
                return int(raw.split("-", 1)[1], 16)
            except Exception:
                return 0
        return 0

    def launch(
        self,
        *,
        executable: str | None = None,
        name: str | None = None,
        args: list[str] | str | None = None,
        cwd: str | None = None,
        folder_path: str | None = None,
        wait_timeout: float = 10.0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Launch an app directly on the virtual display (Route 3, R6)."""
        from windows_mcp_isolated.controller.vdd_launcher import (
            launch_on_virtual_desktop,
            resolve_launch_target,
        )

        try:
            timeout = float(wait_timeout)
        except (TypeError, ValueError) as exc:
            raise WMISError(INVALID_ARGUMENT, "wait_timeout must be a number.") from exc
        if timeout <= 0 or timeout > 120:
            raise WMISError(INVALID_ARGUMENT, "wait_timeout must be between 0 and 120 seconds.")
        with self._op_lock:
            sid = self.resolve_session_id(session_id)
            session = self._get_session(sid)
            if session.state != "active":
                raise WMISError(
                    WINDOW_NOT_SHARED,
                    f"Virtual desktop session {sid} is not active (state={session.state}); launch is unavailable.",
                    details={"session_id": sid, "state": session.state},
                    hint="Retry release/revoke for a restore_failed session, then request a new interact session.",
                )
            self._require_active(session, mutating=True)
            stages: dict[str, float] = {}
            t_resolve = time.perf_counter()
            target = resolve_launch_target(
                executable=executable,
                name=name,
                args=args,
                cwd=cwd,
                folder_path=folder_path,
            )
            stages["resolve"] = round((time.perf_counter() - t_resolve) * 1000.0, 1)
            display = dict(session.display or {})
            launched = launch_on_virtual_desktop(target, display, wait_timeout=timeout)
            with self._lock:
                for win in launched.get("windows") or []:
                    item = dict(win)
                    item["added_by"] = "launched"
                    item["launched"] = True
                    hwnd = int(item.get("hwnd") or 0)
                    if not hwnd:
                        continue
                    record = dict(item)
                    record["launched_at"] = time.time()
                    record["owned_process"] = bool(launched.get("owned_process"))
                    session.launched_windows.append(record)
                    session.allowed_windows[hwnd] = {
                        "hwnd": hwnd,
                        "window_id": str(item.get("window_id") or f"win-{hwnd:x}"),
                        "pid": int(item.get("pid") or 0),
                        "class_name": str(item.get("class_name") or ""),
                        "title": str(item.get("title") or ""),
                        "scope": session.scope,
                        "added_by": "launched",
                        "moved": False,
                        "launched": True,
                    }
                    session.root_windows.add(hwnd)
                session.launched_pids |= {int(p) for p in (launched.get("launched_pids") or [])}
                if launched.get("owned_process"):
                    session.allowed_pids |= {int(p) for p in (launched.get("launched_pids") or [])}
                session.labels.clear()
                session.state = "active"
                session.state_reason = ""
                public = session.public()
            launcher_stages = dict(launched.get("stages") or {})
            combined_stages = {**stages, **launcher_stages}
            combined_stages["total"] = round(float(stages.get("resolve") or 0.0) + float(launcher_stages.get("total") or 0.0), 1)
            after = self._after_action(session)
            with self._lock:
                public = session.public()
            result = dict(launched)
            result["stages"] = combined_stages
            result["session_id"] = sid
            result["session"] = public
            result.update(after)
            note = str(result.get("note") or "")
            if after.get("yielded_after"):
                extra = f"AI now yields after launch ({after.get('state_reason') or 'yielded'})."
                result["note"] = (note + " " + extra).strip()
            logger.info(
                "VirtualDesktop:launch session=%s pid=%s executable=%s windows=%s flash_observed=%s stages=%s",
                sid,
                launched.get("pid"),
                launched.get("executable"),
                [w.get("hwnd") for w in launched.get("windows") or []],
                launched.get("flash_observed"),
                combined_stages,
            )
            self._emit_event(
                "vdd_launch",
                {
                    "session_id": sid,
                    "pid": launched.get("pid"),
                    "executable": launched.get("executable"),
                    "windows": [w.get("hwnd") for w in launched.get("windows") or []],
                    "flash_observed": bool(launched.get("flash_observed")),
                    "result_summary": (
                        f"launched {launched.get('executable')} on virtual desktop {sid} "
                        f"({len(launched.get('windows') or [])} window(s), flash_observed={bool(launched.get('flash_observed'))})"
                    ),
                },
            )
            return result

    def _cancel_pending_timer_locked(self) -> None:
        timer, self._pending_timer = self._pending_timer, None
        if timer is not None:
            timer.cancel()

    @staticmethod
    def _public_pending_locked(request: dict[str, Any]) -> dict[str, Any]:
        remaining = max(0.0, float(request["expires_mono"]) - time.monotonic())
        public = {k: v for k, v in request.items() if k not in {"hwnd", "expires_mono"} and not str(k).startswith("_")}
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
            "_done_event": threading.Event(),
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
            if isinstance(result, dict):
                if isinstance(result.get("windows"), list):
                    approval["windows"] = result.get("windows")
                    approval["window_count"] = int(result.get("window_count") or len(result.get("windows") or []))
                if result.get("status"):
                    approval["result_status"] = str(result.get("status"))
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
                done_event = approval.get("_done_event")
                if isinstance(done_event, threading.Event):
                    done_event.set()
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
    def set_preview_fps(self, fps: float) -> None:
        """Synchronize the runtime preview FPS cap to active WGC captures."""
        try:
            value = float(fps)
            if not (1.0 <= value <= 30.0):
                raise ValueError(f"preview fps out of range: {fps!r}")
        except (TypeError, ValueError) as exc:
            logger.warning("VirtualDesktop:set_preview_fps ignored invalid fps=%r: %s", fps, exc)
            return
        with self._lock:
            self._preview_fps = value
            sessions = list(self._sessions.values())
        # VDD WGC callbacks arrive at the 60 Hz compositor cadence with ~39-44 Hz
        # effective delivery and sub-frame jitter.  Hard-capping capture to 30 in the
        # callback starves the 33.3 ms sender loop (phase misses/duplicates), so for
        # the 30 fps tier keep WGC unthrottled and let the preview loop enforce 30 fps;
        # 10/5 fps tiers still use the Python capture gate to avoid wasted conversions.
        wgc_cap: float | None = None if value >= 30.0 else value
        for session in sessions:
            wgc = getattr(session, "wgc_session", None)
            if wgc is None:
                continue
            setter = getattr(wgc, "set_max_fps", None)
            if not callable(setter):
                continue
            try:
                setter(wgc_cap)
            except Exception as exc:  # noqa: BLE001
                logger.warning("VirtualDesktop:set_preview_fps session=%s failed: %s", session.session_id, exc)

    def _start_monitor_wgc(self, session: VirtualDesktopSession) -> bool:
        try:
            from windows_mcp_isolated.runtime.wgc_capture import WgcMonitorSession

            display = session.display or {}
            index = int(session.vdd_monitor_index or 0)
            if index <= 0:
                index = int(monitor_index_for_display(display))
            fps = max(1.0, min(30.0, float(self._preview_fps)))
            wgc = WgcMonitorSession(
                index,
                minimum_update_interval_ms=None,
                cursor_capture=False,
                draw_border=False,
            )
            setter = getattr(wgc, "set_max_fps", None)
            if callable(setter):
                setter(None if fps >= 30.0 else fps)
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
            session.user_returned_hwnds.discard(hwnd)
            session.adopt_failed.discard(hwnd)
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

    @staticmethod
    def _pending_windows(pending: dict[str, Any]) -> list[dict[str, Any]]:
        raw = pending.get("windows")
        if isinstance(raw, list) and raw:
            return [dict(item) for item in raw if isinstance(item, dict) and int(item.get("hwnd") or 0)]
        hwnd = int(pending.get("hwnd") or 0)
        if not hwnd:
            return []
        return [
            {
                "hwnd": hwnd,
                "window_id": str(pending.get("window_id") or f"win-{hwnd:x}"),
                "pid": int(pending.get("pid") or 0),
                "class_name": str(pending.get("class_name") or ""),
                "title": str(pending.get("title") or ""),
                "scope": str(pending.get("scope") or ""),
            }
        ]

    def _attach_pending_batch(
        self,
        session: VirtualDesktopSession,
        windows: list[dict[str, Any]],
        *,
        added_by: str,
        stages: dict[str, float] | None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for item in windows:
            hwnd = int(item.get("hwnd") or 0)
            wid = str(item.get("window_id") or f"win-{hwnd:x}")
            if hwnd <= 0:
                results.append({"window_id": wid, "hwnd": 0, "ok": False, "status": "failed", "error": "Invalid window handle.", "code": WINDOW_NOT_FOUND})
                continue
            if hwnd in session.allowed_windows or any(int(m.get("hwnd", 0) or 0) == hwnd for m in session.moved_windows):
                results.append({"window_id": wid, "hwnd": hwnd, "ok": True, "status": "already_allowed", "error": "", "code": ""})
                continue
            try:
                self._attach_window_to_session(session, item, added_by=added_by, stages=stages)
                results.append({"window_id": wid, "hwnd": hwnd, "ok": True, "status": "approved", "error": "", "code": ""})
            except WMISError as exc:
                logger.warning(
                    "VirtualDesktop:attach_batch_failed session=%s window_id=%s hwnd=%s code=%s error=%s",
                    session.session_id,
                    wid,
                    hwnd,
                    exc.code,
                    exc,
                )
                results.append({"window_id": wid, "hwnd": hwnd, "ok": False, "status": "failed", "error": str(exc), "code": exc.code})
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "VirtualDesktop:attach_batch_failed session=%s window_id=%s hwnd=%s code=ERROR error=%s",
                    session.session_id,
                    wid,
                    hwnd,
                    exc,
                )
                results.append({"window_id": wid, "hwnd": hwnd, "ok": False, "status": "failed", "error": str(exc), "code": "ERROR"})
        return results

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

            windows = self._pending_windows(pending)
            for item in windows:
                item.setdefault("scope", str(pending.get("scope") or ""))
            batch = bool(pending.get("_batch")) or len(windows) > 1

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
                if windows:
                    if not batch:
                        self._attach_window_to_session(existing, windows[0], added_by="request", stages=stages)
                        with self._lock:
                            if str(pending.get("scope") or "") == "interact":
                                existing.scope = "interact"
                            existing.state = "active"
                            existing.state_reason = ""
                            public = existing.public()
                        return {"status": "approved", "session": public, "joined_session_id": existing.session_id}
                    approval["stage"] = "migrating_windows"
                    results = self._attach_pending_batch(existing, windows, added_by="request", stages=stages)
                    with self._lock:
                        if str(pending.get("scope") or "") == "interact":
                            existing.scope = "interact"
                        existing.state = "active"
                        existing.state_reason = ""
                        public = existing.public()
                    failed = [item for item in results if not item.get("ok")]
                    return {
                        "status": "approved" if not failed else "partial",
                        "session": public,
                        "joined_session_id": existing.session_id,
                        "windows": results,
                        "window_count": len(windows),
                    }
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
            results: list[dict[str, Any]] = []
            try:
                if windows:
                    if not batch:
                        approval["stage"] = "migrating_window"
                        self._attach_window_to_session(session, windows[0], added_by="request", stages=stages)
                    else:
                        approval["stage"] = "migrating_windows"
                        results = self._attach_pending_batch(session, windows, added_by="request", stages=stages)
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
            if windows and batch:
                failed = [item for item in results if not item.get("ok")]
                return {
                    "status": "approved" if not failed else "partial",
                    "session": public,
                    "windows": results,
                    "window_count": len(windows),
                }
            return {"status": "approved", "session": public}

    # ------------------------------------------------------------------
    # Release / revoke / detach
    # ------------------------------------------------------------------
    def _forget_launched_locked(self, session: VirtualDesktopSession) -> int:
        """Drop AI-launched window/process registrations without closing them.

        The user's decision is that AI-launched windows/processes are never actively
        closed on release/revoke; Windows moves them to the physical desktop after the
        virtual display is detached.  Only the session's bookkeeping is removed.
        """
        launched = list(getattr(session, "launched_windows", []) or [])
        count = 0
        launched_hwnds: set[int] = set()
        for item in launched:
            hwnd = int(item.get("hwnd", 0) or 0)
            if hwnd:
                launched_hwnds.add(hwnd)
                session.allowed_windows.pop(hwnd, None)
                session.root_windows.discard(hwnd)
            count += 1
        # Also drop launched entries that were only recorded in allowed_windows.
        for hwnd, meta in list(session.allowed_windows.items()):
            if str(meta.get("added_by") or "") == "launched" or bool(meta.get("launched")):
                session.allowed_windows.pop(hwnd, None)
                session.root_windows.discard(hwnd)
                if int(hwnd) not in launched_hwnds:
                    count += 1
        launched_pids = set(int(p) for p in (getattr(session, "launched_pids", set()) or set()))
        if launched_pids:
            remaining_pids = {int(meta.get("pid") or 0) for meta in session.allowed_windows.values()}
            session.allowed_pids -= {pid for pid in launched_pids if pid not in remaining_pids}
            try:
                session.launched_pids.clear()
            except Exception:
                pass
        if hasattr(session, "launched_windows"):
            session.launched_windows.clear()
        if hasattr(session, "launched_jobs"):
            session.launched_jobs.clear()
        return count

    def _restore_session_windows(self, session: VirtualDesktopSession) -> dict[str, Any]:
        try:
            self._close_wgc(session)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VirtualDesktop:restore close_wgc failed session=%s: %s", session.session_id, exc)
        try:
            journal = self._journal()
        except Exception as exc:  # noqa: BLE001
            session.vdd_restore_status = f"failed:journal_error: {exc}"
            return {
                "restored": False,
                "reason": f"journal_error: {exc}",
                "expected": bool(session.moved_windows),
                "result_rect": {},
                "restore_status": session.vdd_restore_status,
                "windows": [],
                "failed_windows": [int(item.get("hwnd", 0) or 0) for item in session.moved_windows],
            }
        if not session.moved_windows:
            session.vdd_restore_status = "restored"
            journal_error = ""
            try:
                journal.remove(session.session_id)
            except Exception as exc:  # noqa: BLE001
                journal_error = f"journal_error: {exc}"
                session.vdd_restore_status = f"failed:{journal_error}"
            return {
                "restored": not bool(journal_error),
                "reason": journal_error,
                "expected": False,
                "result_rect": {},
                "restore_status": session.vdd_restore_status,
                "windows": [],
                "failed_windows": [],
            }
        records = [dict(item) for item in session.moved_windows]
        try:
            results = restore_window_records(records, restore_fn=restore_window)
        except Exception as exc:  # noqa: BLE001
            # A failure restoring one session must never abort other sessions.
            results = [
                {
                    "hwnd": int(item.get("hwnd", 0) or 0),
                    "restored": False,
                    "reason": f"error: {exc}",
                    "result_rect": {},
                }
                for item in records
            ]

        # A window that was closed (by the app/user/AI close_window) no longer needs restoring.
        def _ok(item: dict[str, Any]) -> bool:
            return bool(item.get("restored")) or str(item.get("reason") or "") == "window_lost"

        restored = all(_ok(item) for item in results)
        first_failure = next((item for item in results if not _ok(item)), None)
        reason = str(first_failure.get("reason", "restore_failed")) if first_failure else ""
        if restored:
            try:
                journal.remove(session.session_id)
            except Exception as exc:  # noqa: BLE001
                restored = False
                reason = f"journal_error: {exc}"
        if restored:
            session.vdd_restore_status = "restored"
            session.moved_windows = []
            session.allowed_windows.clear()
            session.allowed_pids.clear()
            session.root_windows.clear()
            session.user_returned_hwnds.clear()
        else:
            reason = reason or "restore_failed"
            session.vdd_restore_status = f"failed:{reason}"
            by_hwnd = {int(item.get("hwnd", 0) or 0): item for item in results}
            updated: list[dict[str, Any]] = []
            for record in records:
                rec = dict(record)
                hwnd = int(rec.get("hwnd", 0) or 0)
                outcome = by_hwnd.get(hwnd, {})
                if not outcome.get("restored") and str(outcome.get("reason") or "") != "window_lost":
                    rec["phase"] = "restore_failed"
                    rec["restore_failure"] = outcome.get("reason", "restore_failed")
                else:
                    rec["phase"] = "restored" if outcome.get("restored") else "window_lost"
                updated.append(rec)
            session.moved_windows = updated
            try:
                journal.upsert(self._journal_entry_for_session(session, phase="restore_failed"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("VirtualDesktop:restore journal write failed session=%s: %s", session.session_id, exc)
        failed_windows = [
            int(item.get("hwnd", 0) or 0)
            for item in results
            if not _ok(item)
        ]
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
            "failed_windows": failed_windows,
        }

    def _cancel_pending_requests(self) -> bool:
        with self._lock:
            had_pending = self._pending is not None or self._pending_timer is not None
            self._pending = None
            self._cancel_pending_timer_locked()
            return had_pending

    def _wait_for_running_approvals(self, timeout_s: float = 20.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._lock:
                active = [a for a in self._approvals_active.values() if a.get("state") == "approving"]
            if not active:
                return
            for record in active:
                event = record.get("_done_event")
                remaining = max(0.0, deadline - time.monotonic())
                if isinstance(event, threading.Event):
                    event.wait(min(max(0.01, remaining), 0.25))
            time.sleep(0.005)

    def _acquire_release_op_lock(self) -> bool:
        """Serialise release/revoke after in-flight approvals without deadlocking.

        Returns True when a pending request/timer was cancelled while waiting.
        """
        pending_cancelled = False
        while True:
            pending_cancelled = self._cancel_pending_requests() or pending_cancelled
            self._wait_for_running_approvals()
            self._op_lock.acquire()
            with self._lock:
                pending_cancelled = self._cancel_pending_requests() or pending_cancelled
                still_running = any(a.get("state") == "approving" for a in self._approvals_active.values())
            if not still_running:
                return pending_cancelled
            # An approval started while we waited; release the lock and wait for it.
            self._op_lock.release()
            self._wait_for_running_approvals()

    def _mark_approval_released_locked(self, session: VirtualDesktopSession, *, reason: str) -> None:
        public = session.public()
        now = time.time()
        records: list[dict[str, Any]] = []
        candidates = list(self._approvals_active.values()) + ([self._approval_last] if self._approval_last else [])
        for record in candidates:
            if not isinstance(record, dict) or any(record is existing for existing in records):
                continue
            records.append(record)
        for record in records:
            session_id = str(record.get("session_id") or (record.get("session") or {}).get("session_id") or "")
            if session_id != session.session_id:
                continue
            record["session"] = public
            record["released_at"] = now
            record["release_reason"] = reason

    def _release_one_locked(self, session: VirtualDesktopSession, *, reason: str) -> dict[str, Any]:
        with self._lock:
            session.state = "restoring"
            session.state_reason = ""
            session.vdd_restore_status = "restoring"
        released_launched = 0
        try:
            with self._lock:
                released_launched = self._forget_launched_locked(session)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VirtualDesktop:release forget launched failed session=%s: %s", session.session_id, exc)
        try:
            restored = self._restore_session_windows(session)
        except Exception as exc:  # noqa: BLE001
            failure = f"error: {exc}"
            session.vdd_restore_status = f"failed:{failure}"
            restored = {"restored": False, "reason": failure, "windows": [], "failed_windows": []}
        ok = bool(restored.get("restored"))
        failure_reason = str(restored.get("reason") or "")
        with self._lock:
            if ok:
                session.state = "released"
                session.state_reason = ""
                self._sessions.pop(session.session_id, None)
            else:
                failure_reason = failure_reason or "restore_failed"
                session.state = "restore_failed"
                session.state_reason = failure_reason
                session.vdd_restore_status = f"failed:{failure_reason}"
            self._mark_approval_released_locked(session, reason=reason)
            public = session.public()
        result: dict[str, Any] = {
            "session_id": session.session_id,
            "share_id": session.session_id,
            "ok": ok,
            "restored": ok,
            "restore_status": session.vdd_restore_status,
            "restore_reason": "" if ok else failure_reason,
            "failed_windows": [int(h) for h in (restored.get("failed_windows") or [])],
            "restore_windows": list(restored.get("windows") or []),
            # Kept for backwards compatibility: launched windows are never closed on release.
            "closed_launched": [],
            "released_launched": int(released_launched),
            "state": session.state,
            "note": (
                "AI-launched windows/processes were left running; Windows moves them to the physical desktop after the virtual display detaches."
                if released_launched
                else ""
            ),
        }
        log = logger.info if ok else logger.error
        log(
            "VirtualDesktop:release session=%s reason=%s ok=%s restore_status=%s failed_windows=%s released_launched=%s",
            session.session_id,
            reason,
            ok,
            session.vdd_restore_status,
            result["failed_windows"],
            released_launched,
        )
        self._emit_event(
            "vdd_release",
            {
                "session_id": session.session_id,
                "reason": reason,
                "ok": ok,
                "restore_status": session.vdd_restore_status,
                "result_summary": (
                    f"virtual desktop {session.session_id} {reason}: windows restored"
                    if ok
                    else f"virtual desktop {session.session_id} {reason} failed: {failure_reason}"
                ),
            },
        )
        return result

    def _release_sessions(
        self,
        session_id: str | None,
        *,
        reason: str,
        none_status: str,
        success_status: str,
        explicit: bool,
    ) -> dict[str, Any]:
        locked = False
        try:
            pending_cancelled = self._acquire_release_op_lock()
            locked = True
            with self._lock:
                if session_id:
                    session = self._sessions.get(str(session_id))
                    if session is None:
                        raise WMISError(WINDOW_NOT_SHARED, f"No active virtual desktop session {session_id!r}.")
                    sessions = [session]
                else:
                    sessions = list(self._sessions.values())
            if not sessions:
                return {
                    "status": none_status,
                    "session_ids": [],
                    "restores": [],
                    "ok": True,
                    "failed_sessions": [],
                    "pending_cancelled": bool(pending_cancelled),
                }
            results = [self._release_one_locked(session, reason=reason) for session in sessions]
            failed_sessions = [item["session_id"] for item in results if not item.get("ok")]
            ok = not failed_sessions
            aggregate_status = success_status if ok else "partial"
            if explicit:
                item = dict(results[0])
                return {
                    "status": "revoked" if (ok and reason == "revoked") else ("released" if (ok and reason == "released") else "restore_failed"),
                    **item,
                    "pending_cancelled": bool(pending_cancelled),
                }
            return {
                "status": aggregate_status,
                "session_ids": [item["session_id"] for item in results],
                "restores": results,
                "ok": ok,
                "failed_sessions": failed_sessions,
                "pending_cancelled": bool(pending_cancelled),
            }
        finally:
            if locked:
                self._op_lock.release()

    def release_session(self, session_id: str | None = None) -> dict[str, Any]:
        return self._release_sessions(
            session_id,
            reason="released",
            none_status="nothing_to_release",
            success_status="released",
            explicit=bool(session_id),
        )

    def revoke(self, session_id: str | None = None) -> dict[str, Any]:
        """User-initiated recall from monitor / local control API."""
        return self._release_sessions(
            session_id,
            reason="revoked",
            none_status="nothing_to_release",
            success_status="revoked",
            explicit=bool(session_id),
        )

    def release_all(self) -> dict[str, Any]:
        result = self._release_sessions(
            None,
            reason="stopped",
            none_status="released",
            success_status="released",
            explicit=False,
        )
        if not result.get("ok"):
            logger.error(
                "VirtualDesktop:release_all failed_sessions=%s details=%s",
                result.get("failed_sessions"),
                result.get("restores"),
            )
        return result

    def _resolve_attached_hwnd_locked(self, session: VirtualDesktopSession, window_id: str) -> int:
        raw = str(window_id or "").strip()
        if not raw:
            raise ValueError("window_id is required for detach_window")
        hwnd = 0
        if raw.startswith("win-"):
            try:
                hwnd = int(raw.split("-", 1)[1], 16)
            except Exception as exc:
                raise ValueError(f"Invalid window_id: {window_id!r}") from exc
        known: set[int] = set(session.allowed_windows.keys())
        known.update(int(item.get("hwnd", 0) or 0) for item in session.moved_windows)
        known.update(int(item.get("hwnd", 0) or 0) for item in session.launched_windows)
        if hwnd and hwnd in known:
            return hwnd
        for h, meta in session.allowed_windows.items():
            if str(meta.get("window_id") or "") == raw:
                return int(h)
        for item in session.moved_windows:
            if str(item.get("window_id") or "") == raw:
                return int(item.get("hwnd", 0) or 0)
        for item in session.launched_windows:
            if str(item.get("window_id") or "") == raw:
                return int(item.get("hwnd", 0) or 0)
        raise WMISError(WINDOW_NOT_FOUND, f"Window {window_id!r} is not attached to the virtual desktop.")

    def _detach_one_locked(self, session: VirtualDesktopSession, window_id: str, *, source: str) -> dict[str, Any]:
        raw = str(window_id or "").strip()
        target_hwnd = self._resolve_attached_hwnd_locked(session, raw)
        record = next((item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) == int(target_hwnd)), None)
        meta = session.allowed_windows.get(int(target_hwnd))
        if record is None:
            launched = any(int(item.get("hwnd", 0) or 0) == int(target_hwnd) for item in session.launched_windows) or (
                isinstance(meta, dict) and (str(meta.get("added_by") or "") == "launched" or bool(meta.get("launched")))
            )
            if launched:
                raise WMISError(
                    UNSUPPORTED_INTERACTION,
                    f"Window {raw!r} was launched by AI on the virtual desktop and cannot be returned individually.",
                    details={"window_id": raw, "hwnd": int(target_hwnd), "reason": "launched_window"},
                    hint="Use VirtualDesktop(action='close_window', window_id=...) to close it, or release/收回虚拟桌面 to return everything.",
                )
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                f"Window {raw!r} was not migrated from the physical desktop and cannot be returned individually.",
                details={"window_id": raw, "hwnd": int(target_hwnd), "reason": "not_migrated"},
                hint="Only windows moved onto the virtual desktop by attach_window/request can be returned individually; use close_window or release/收回虚拟桌面.",
            )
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
        session.launched_windows = [item for item in session.launched_windows if int(item.get("hwnd", 0) or 0) != int(target_hwnd)]
        launched_pids_still = {int(item.get("pid") or 0) for item in session.launched_windows}
        session.launched_pids = {pid for pid in session.launched_pids if pid in launched_pids_still}
        pid = int((meta or {}).get("pid") or record.get("pid") or (api.get_window_pid(int(target_hwnd)) if api.is_window(int(target_hwnd)) else 0))
        if pid and not any(int(m.get("pid") or 0) == pid for m in session.allowed_windows.values()):
            session.allowed_pids.discard(pid)
        # Remember explicitly returned windows so same-PID adoption/evaluation never pulls
        # them back onto the virtual display or yields with app_window_opened.
        session.user_returned_hwnds.add(int(target_hwnd))
        session.adopt_failed.discard(int(target_hwnd))
        session.labels.clear()
        if session.moved_windows:
            self._sync_session_journal(session, phase="placed")
        else:
            self._journal().remove(session.session_id)
        session.state = "active"
        session.state_reason = ""
        logger.info(
            "VirtualDesktop:detach_window session=%s window_id=%s hwnd=%s source=%s ok=True",
            session.session_id,
            raw,
            int(target_hwnd),
            source,
        )
        self._emit_event(
            "vdd_detach_window",
            {
                "session_id": session.session_id,
                "window_id": raw,
                "hwnd": int(target_hwnd),
                "source": source,
                "ok": True,
                "result_summary": f"window {raw} returned to the physical desktop; session {session.session_id} remains active",
            },
        )
        return {"window_id": raw, "hwnd": int(target_hwnd), "ok": True, "status": "detached", "error": "", "code": "", "source": source}

    def detach_window(
        self,
        window_id: str | None = None,
        session_id: str | None = None,
        *,
        window_ids: Any = None,
        source: str = "ai",
    ) -> dict[str, Any]:
        source_norm = str(source or "ai").strip()[:40] or "ai"
        batch = window_ids is not None
        ids = normalize_window_ids(window_id, window_ids)
        if not ids:
            raise ValueError("window_id is required for detach_window")
        with self._lock:
            if session_id:
                session = self._sessions.get(str(session_id))
            else:
                session = next(iter(self._sessions.values()), None)
            if session is None:
                raise WMISError(WINDOW_NOT_SHARED, "No active virtual desktop session.")
            if not batch:
                raw = ids[0]
                try:
                    item = self._detach_one_locked(session, raw, source=source_norm)
                except WMISError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise WMISError(VDD_UNAVAILABLE, f"Could not return the window to the physical desktop: {exc}") from exc
                return {
                    "status": "detached",
                    "session_id": session.session_id,
                    "window_id": raw,
                    "hwnd": item["hwnd"],
                    "source": source_norm,
                    "session": session.public(),
                }
            results: list[dict[str, Any]] = []
            for wid in ids:
                try:
                    item = self._detach_one_locked(session, wid, source=source_norm)
                    results.append({**item, "ok": True, "status": "detached", "error": "", "code": ""})
                except WMISError as exc:
                    results.append(
                        {
                            "window_id": wid,
                            "hwnd": int((exc.details or {}).get("hwnd") or 0),
                            "ok": False,
                            "status": "failed",
                            "error": str(exc),
                            "code": exc.code,
                            "source": source_norm,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    results.append(
                        {
                            "window_id": wid,
                            "hwnd": 0,
                            "ok": False,
                            "status": "failed",
                            "error": f"Could not return the window to the physical desktop: {exc}",
                            "code": VDD_UNAVAILABLE,
                            "source": source_norm,
                        }
                    )
            detached_count = sum(1 for item in results if item.get("ok"))
            failed_count = sum(1 for item in results if not item.get("ok"))
            if failed_count == 0:
                status = "detached"
            elif detached_count:
                status = "partial"
            else:
                status = "failed"
            return {
                "status": status,
                "ok": failed_count == 0,
                "detached": detached_count > 0,
                "detached_count": detached_count,
                "failed_count": failed_count,
                "session_id": session.session_id,
                "windows": results,
                "source": source_norm,
                "session": session.public(),
            }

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
                if int(hwnd) in session.user_returned_hwnds:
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
                if int(hwnd) in session.user_returned_hwnds:
                    continue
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
                meta_existing = session.allowed_windows.get(int(hwnd))
                if isinstance(meta_existing, dict) and str(meta_existing.get("added_by") or "") == "launched":
                    continue
                if any(int(item.get("hwnd", 0) or 0) == int(hwnd) for item in session.launched_windows):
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
        for record in list(session.launched_windows):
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
                logger.warning("could not re-show launched window %s on virtual desktop: %s", hwnd, exc)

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
        if session.state in {"restore_failed", "restoring", "released"}:
            return []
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
            if session.state not in {"restore_failed", "restoring"}:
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
        try:
            failures = self.journal_restore_failures()
        except Exception:
            failures = []
        if failures:
            status["journal_restore_failures"] = failures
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
    ) -> tuple[Any, Any, str, float | None, int | None, float | None]:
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
        seq = int(getattr(frame, "seq", 0) or 0) or None
        frame_ts = float(getattr(frame, "timestamp", 0.0) or 0.0) or None
        return frame.bgr, rect, "wgc-monitor", round(max(0.0, time.time() - frame.timestamp), 3), seq, frame_ts

    def _capture(self, session: VirtualDesktopSession) -> dict[str, Any]:
        rect, w, h = self._capture_geometry(session)
        t0 = time.perf_counter()
        bgr, image_rect, capture_source, frame_age_s, _frame_seq, _frame_ts = self._capture_source_bgr(session, rect, w, h)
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

    def _note_preview_exception(self, session_id: str, phase: str, exc: Exception) -> None:
        now = time.monotonic()
        if now - self._preview_error_log_at >= 10.0:
            self._preview_error_log_at = now
            logger.warning("VirtualDesktop:preview %s failed session=%s: %s", phase, session_id, exc)

    def _refresh_preview_maintenance(self, session: VirtualDesktopSession, now: float) -> None:
        try:
            self._evaluate(session)
        except Exception as exc:  # noqa: BLE001
            self._note_preview_exception(session.session_id, "evaluate", exc)
        try:
            allowed = self._allowed_display_windows(session)
        except Exception as exc:  # noqa: BLE001
            self._note_preview_exception(session.session_id, "allowed_windows", exc)
            allowed = list(session.preview_allowed_windows)
        with self._lock:
            session.preview_allowed_windows = [dict(w) for w in allowed]
            session.preview_meta_at = now
            session.preview_last_eval_at = now

    def _preview_meta(
        self,
        session: VirtualDesktopSession,
        *,
        image_rect: Any,
        capture_source: str,
        frame_age_s: float | None,
        meta_w: int,
        meta_h: int,
        pw: int,
        ph: int,
        frame_seq: int | None,
        frame_timestamp: float | None,
    ) -> dict[str, Any]:
        with self._lock:
            scope = session.scope
            state = session.state
            state_reason = session.state_reason
            pointer = dict(session.pointer)
            display_device = str((session.display or {}).get("device", ""))
            display_rect = dict((session.display or {}).get("rect") or {})
            monitor_index = int(session.vdd_monitor_index or 0)
            approved_by = session.approved_by
            allowed_windows = [dict(w) for w in session.preview_allowed_windows]
        return {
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
            "frame_seq": frame_seq,
            "frame_timestamp": frame_timestamp,
            "frame_age_ms": None if frame_age_s is None else round(frame_age_s * 1000, 1),
            "captured_at": time.time(),
            "windows": [],
            "degraded_windows": [],
        }

    def preview_raw(
        self,
        session_id: str,
        *,
        max_width: int | None = None,
        max_height: int | None = None,
        known_seq: int | None = None,
    ) -> dict[str, Any]:
        session = self._get_session(session_id)
        now = time.monotonic()
        if (
            session.preview_last_eval_at <= 0.0
            or (now - session.preview_last_eval_at) >= PREVIEW_MAINTENANCE_INTERVAL_S
        ):
            self._refresh_preview_maintenance(session, now)
        rect, w, h = self._capture_geometry(session)
        # Fast path: the caller already has the last JPEG and WGC has no newer frame;
        # return metadata only so no capture copy/resize is repeated for a keepalive frame.
        if known_seq is not None:
            wgc = session.wgc_session
            if wgc is not None and not getattr(wgc, "closed", True) and getattr(wgc, "error", None) is None:
                try:
                    frame = wgc.latest_frame(max_age_s=None)
                except Exception:
                    frame = None
                frame_seq_now = int(getattr(frame, "seq", 0) or 0) if frame is not None else 0
                if (
                    frame is not None
                    and frame_seq_now == int(known_seq)
                    and int(getattr(frame, "width", 0)) == w
                    and int(getattr(frame, "height", 0)) == h
                ):
                    meta_w, meta_h = int(frame.width), int(frame.height)
                    box_w = max(1, int(max_width) if max_width else meta_w)
                    box_h = max(1, int(max_height) if max_height else meta_h)
                    scale = min(box_w / float(meta_w), box_h / float(meta_h), 1.0)
                    pw = max(1, int(round(meta_w * scale)))
                    ph = max(1, int(round(meta_h * scale)))
                    frame_ts = float(getattr(frame, "timestamp", 0.0) or 0.0) or None
                    frame_age_s = round(max(0.0, time.time() - float(frame_ts if frame_ts is not None else time.time())), 3)
                    preview_meta = self._preview_meta(
                        session,
                        image_rect=rect,
                        capture_source="wgc-monitor",
                        frame_age_s=frame_age_s,
                        meta_w=meta_w,
                        meta_h=meta_h,
                        pw=pw,
                        ph=ph,
                        frame_seq=frame_seq_now,
                        frame_timestamp=frame_ts,
                    )
                    with self._lock:
                        session.preview_meta_at = now
                    return {
                        "meta": preview_meta,
                        "bgr": None,
                        "frame_seq": frame_seq_now,
                        "frame_timestamp": frame_ts,
                        "reused": True,
                    }
        try:
            import cv2

            bgr, image_rect, capture_source, frame_age_s, frame_seq, frame_timestamp = self._capture_source_bgr(session, rect, w, h)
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
        preview_meta = self._preview_meta(
            session,
            image_rect=image_rect,
            capture_source=capture_source,
            frame_age_s=frame_age_s,
            meta_w=meta_w,
            meta_h=meta_h,
            pw=pw,
            ph=ph,
            frame_seq=frame_seq,
            frame_timestamp=frame_timestamp,
        )
        with self._lock:
            session.preview_meta_at = time.monotonic()
        return {
            "meta": preview_meta,
            "bgr": bgr,
            "frame_seq": frame_seq,
            "frame_timestamp": frame_timestamp,
        }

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
            launched_record = next((item for item in session.launched_windows if int(item.get("hwnd", 0) or 0) == hwnd), None)

            def _mark_ai_minimized(value: bool) -> None:
                for target_record in (record, launched_record):
                    if target_record is None:
                        continue
                    if value:
                        target_record["ai_minimized"] = True
                    else:
                        target_record.pop("ai_minimized", None)

            if action == "minimize_window":
                ok = api.post_message(hwnd, api.WM_SYSCOMMAND, 0xF020, 0)  # SC_MINIMIZE
                _mark_ai_minimized(True)
                note = "Posted WM_SYSCOMMAND SC_MINIMIZE to the window on the virtual desktop."
            elif action == "maximize_window":
                _mark_ai_minimized(False)
                ok = api.post_message(hwnd, api.WM_SYSCOMMAND, 0xF030, 0)  # SC_MAXIMIZE
                note = "Posted WM_SYSCOMMAND SC_MAXIMIZE to the window on the virtual desktop."
            elif action == "restore_window":
                _mark_ai_minimized(False)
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
                    session.launched_windows = [item for item in session.launched_windows if int(item.get("hwnd", 0) or 0) != hwnd]
                    session.allowed_windows.pop(hwnd, None)
                    session.root_windows.discard(hwnd)
                    if not any(int(m.get("hwnd", 0) or 0) == hwnd for m in session.moved_windows):
                        remaining_pids = {int(meta.get("pid") or 0) for meta in session.allowed_windows.values()}
                        session.allowed_pids &= remaining_pids
                    launched_pids_still = {int(item.get("pid") or 0) for item in session.launched_windows}
                    session.launched_pids = {pid for pid in session.launched_pids if pid in launched_pids_still}
                    if session.moved_windows:
                        self._sync_session_journal(session, phase="placed")
                    else:
                        try:
                            self._journal().remove(session.session_id)
                        except Exception:
                            logger.warning("VirtualDesktop:close_window journal cleanup failed for %s", session.session_id)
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

    def _mouse_context(self, target: int) -> tuple[str, list[str], list[str]]:
        from windows_mcp_isolated.controller import vdd_input

        limitations: list[str] = []
        notes: list[str] = []
        try:
            target_class = api.get_class_name(target)
        except Exception:
            target_class = ""
        root_class = target_class
        try:
            root = api.get_ancestor(target, api.GA_ROOT) or target
            root_class = api.get_class_name(root)
        except Exception:
            root_class = target_class
        if vdd_input.WIN11_DESKTOP_POPUP_CLASS in {target_class, root_class}:
            limitations.append(vdd_input.WIN11_DESKTOP_POPUP_LIMITATION)
            notes.append(vdd_input.WIN11_DESKTOP_POPUP_NOTE)
        return target_class, limitations, notes

    def mouse_move(self, session_id: str, x: int, y: int) -> dict[str, Any]:
        return self.click(session_id, x, y, clicks=0)

    def hold(self, session_id: str, x: int, y: int, *, button: str = "left", hold_ms: int = 800) -> dict[str, Any]:
        return self.click(session_id, x, y, button=button, clicks=1, hold_ms=hold_ms)

    def click(
        self,
        session_id: str,
        x: int,
        y: int,
        *,
        button: str = "left",
        clicks: int = 1,
        hold_ms: int = 0,
        double_click_interval_ms: float = 60.0,
    ) -> dict[str, Any]:
        from windows_mcp_isolated.controller import vdd_input

        if button not in {"left", "right", "middle"}:
            raise ValueError("button must be 'left', 'right' or 'middle'")
        if clicks < 0:
            raise ValueError("clicks must be 0 or more")
        try:
            hold = int(hold_ms or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("hold_ms must be an integer between 0 and 60000") from exc
        if hold < 0 or hold > 60000:
            raise ValueError("hold_ms must be between 0 and 60000")
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            target = self._target_at(session, int(x), int(y))
            session.focus_hwnd = int(target)
            target_class, limitations, notes = self._mouse_context(target)
            cx, cy = api.screen_to_client(target, int(x), int(y))
            lp = self._mouse_lparam(cx, cy)
            if clicks == 0:
                self._update_pointer(session, int(x), int(y), action="move", down=False, press=False)
                api.post_message(target, vdd_input.WM_MOUSEMOVE, 0, lp)
            else:
                spec = vdd_input.BUTTON_SPECS[button]
                down, up, dbl, mk = spec
                # A long press must not post a zero-button hover WM_MOUSEMOVE first:
                # Chromium calls TrackMouseEvent(TME_LEAVE) on an uncaptured mouse move
                # and, since the physical cursor is not on the virtual display, Windows
                # posts WM_MOUSELEAVE almost immediately. Pages cancel long-press timers
                # on mouseleave (observed on Bilibili's 3s one-click triple like button).
                # Pressing directly lets the page's timer survive; keep-alive moves after
                # the press carry MK_* while the pointer is tracked.
                if hold <= 0:
                    api.post_message(target, vdd_input.WM_MOUSEMOVE, 0, lp)
                if clicks == 1:
                    api.post_message(target, down, mk, lp)
                    self._update_pointer(session, int(x), int(y), action="click", down=True, press=True)
                    if hold > 0:
                        remaining = hold / 1000.0
                        while remaining > 0:
                            chunk = min(0.1, remaining)
                            time.sleep(chunk)
                            remaining -= chunk
                            if remaining > 0:
                                api.post_message(target, vdd_input.WM_MOUSEMOVE, mk, lp)
                    api.post_message(target, up, 0, lp)
                    self._update_pointer(session, int(x), int(y), action="click", down=False, press=False)
                else:
                    messages = vdd_input.click_messages(button, clicks, lp)
                    for index, (msg, wparam, lparam) in enumerate(messages):
                        api.post_message(target, msg, wparam, lparam)
                        if msg == down:
                            self._update_pointer(session, int(x), int(y), action="click", down=True, press=True)
                            if hold > 0:
                                time.sleep(hold / 1000.0)
                        elif msg == dbl:
                            self._update_pointer(session, int(x), int(y), action="click", down=True, press=False)
                        elif msg == up:
                            self._update_pointer(session, int(x), int(y), action="click", down=False, press=False)
                        if index == 1 and clicks > 1:
                            time.sleep(max(0.0, float(double_click_interval_ms)) / 1000.0)
            after = self._after_action(session)
            result: dict[str, Any] = {
                "ok": True,
                "method": "win32_post_message",
                "verified": "unverified",
                "session_id": session.session_id,
                "share_id": session.session_id,
                "screen_point": [int(x), int(y)],
                "button": button,
                "clicks": int(clicks),
                "hold_ms": int(hold),
                "target_class": target_class,
                **after,
            }
            if limitations:
                result["limitations"] = list(limitations)
            default_note = (
                "Moved the logical pointer on the virtual desktop; the physical cursor/keyboard were not touched."
                if clicks == 0
                else "Posted message to the allowed window on the virtual desktop; the physical cursor/keyboard were not touched. Verify with a fresh Snapshot(target='vdd')."
            )
            note_parts: list[str] = []
            if after.get("yielded_after"):
                if "app_window_opened" in str(after.get("state_reason") or ""):
                    note_parts.append(
                        "The app opened a new window that could not be migrated to the virtual desktop; AI now yields. Call Snapshot(target='vdd') to refresh."
                    )
                else:
                    note_parts.append("AI now yields on the virtual desktop; inspect the state reason and Snapshot again.")
            else:
                note_parts.append(default_note)
            note_parts.extend(notes)
            result["note"] = " ".join(note_parts)
            return result

    def drag(
        self,
        session_id: str,
        from_xy: tuple[int, int] | None,
        to_xy: tuple[int, int],
        *,
        button: str = "left",
        steps: int = 0,
        duration_ms: float | None = None,
        hold_ms: int = 0,
        step_delay_ms: float | None = None,
    ) -> dict[str, Any]:
        from windows_mcp_isolated.controller import vdd_input

        if button not in {"left", "right", "middle"}:
            raise ValueError("button must be 'left', 'middle' or 'right'")
        try:
            hold = int(hold_ms or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("hold_ms must be an integer between 0 and 60000") from exc
        if hold < 0 or hold > 60000:
            raise ValueError("hold_ms must be between 0 and 60000")
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            if from_xy is None:
                pointer = dict(session.pointer or {})
                if not pointer.get("visible"):
                    raise WMISError(
                        INVALID_ARGUMENT,
                        "Drag requires from_loc when no logical pointer position is known on the virtual desktop.",
                    )
                start = (int(pointer.get("x") or 0), int(pointer.get("y") or 0))
            else:
                start = (int(from_xy[0]), int(from_xy[1]))
            end = (int(to_xy[0]), int(to_xy[1]))
            display_rect = self._display_rect_tuple(session)
            if display_rect is None:
                raise WMISError(UNSUPPORTED_INTERACTION, "The shared virtual display is no longer available.")
            steps_count = int(steps) if steps and int(steps) > 0 else vdd_input.drag_steps(start, end)
            steps_count = max(1, min(120, steps_count))
            duration = float(duration_ms) if duration_ms is not None else vdd_input.drag_duration_ms(steps_count)
            if duration < 0:
                raise ValueError("duration_ms must not be negative")
            if step_delay_ms is None:
                delay_ms = duration / float(steps_count)
            else:
                delay_ms = max(0.0, float(step_delay_ms))
            points = vdd_input.interpolate_points(start, end, steps_count)

            # Validate both endpoints and every intermediate point before pressing:
            # all points must be inside the VDD rect and hit the same top-level allowed window.
            start_hit = self._target_at(session, start[0], start[1])
            try:
                start_root = int(api.get_ancestor(start_hit, api.GA_ROOT) or start_hit)
            except Exception:
                start_root = int(start_hit)
            try:
                start_root_class = str(api.get_class_name(start_root) or "")
            except Exception:
                start_root_class = ""
            for px, py in points:
                if not _point_in_rect(int(px), int(py), display_rect):
                    raise WMISError(
                        UNSUPPORTED_INTERACTION,
                        "Drag path leaves the shared virtual display.",
                        details={"point": [int(px), int(py)], "display_rect": display_rect},
                    )
                point_hit = self._target_at(session, int(px), int(py))
                try:
                    point_root = int(api.get_ancestor(point_hit, api.GA_ROOT) or point_hit)
                except Exception:
                    point_root = int(point_hit)
                if point_root != start_root:
                    raise WMISError(
                        UNSUPPORTED_INTERACTION,
                        "Cross-window drags are not supported: the drag path left the starting top-level window.",
                        details={"start_root": start_root, "point_root": point_root, "point": [int(px), int(py)]},
                    )
            spec = vdd_input.BUTTON_SPECS[button]
            down, up, _dbl, mk = spec
            current_target = start_hit
            start_cx, start_cy = api.screen_to_client(current_target, start[0], start[1])
            start_lp = self._mouse_lparam(start_cx, start_cy)
            limitations: list[str] = []
            notes: list[str] = []
            if start_root_class in {"CabinetWClass", "ExploreWClass"}:
                try:
                    hit_class = str(api.get_class_name(start_hit) or "")
                except Exception:
                    hit_class = ""
                if hit_class in {"DirectUIHWND", "SysListView32", "SHELLDLL_DefView"}:
                    limitations.append(vdd_input.EXPLORER_FILE_DRAG_LIMITATION)
                    notes.append(vdd_input.EXPLORER_FILE_DRAG_NOTE)
            # Hold drags use the same press-first sequence as click(hold_ms): a hover
            # WM_MOUSEMOVE before the press makes Chromium post an immediate
            # WM_MOUSELEAVE (physical cursor elsewhere), cancelling page long-press timers.
            if hold <= 0:
                api.post_message(current_target, vdd_input.WM_MOUSEMOVE, 0, start_lp)
            api.post_message(current_target, down, mk, start_lp)
            self._update_pointer(session, start[0], start[1], action="drag", down=True, press=True)
            if hold > 0:
                time.sleep(hold / 1000.0)
            last_x, last_y = start
            last_lp = start_lp
            try:
                for index in range(1, len(points)):
                    px, py = points[index]
                    if not _point_in_rect(int(px), int(py), display_rect):
                        raise WMISError(UNSUPPORTED_INTERACTION, "Drag path left the shared virtual display mid-drag.", details={"point": [px, py]})
                    point_hit = self._target_at(session, int(px), int(py))
                    try:
                        point_root = int(api.get_ancestor(point_hit, api.GA_ROOT) or point_hit)
                    except Exception:
                        point_root = int(point_hit)
                    if point_root != start_root:
                        raise WMISError(
                            UNSUPPORTED_INTERACTION,
                            "Drag path crossed into another window mid-drag.",
                            details={"start_root": start_root, "point_root": point_root, "point": [px, py]},
                        )
                    cx, cy = api.screen_to_client(point_hit, int(px), int(py))
                    lp = self._mouse_lparam(cx, cy)
                    api.post_message(point_hit, vdd_input.WM_MOUSEMOVE, mk, lp)
                    self._update_pointer(session, int(px), int(py), action="drag", down=True, press=False)
                    current_target = point_hit
                    last_x, last_y, last_lp = int(px), int(py), lp
                    if index < len(points) - 1 and delay_ms > 0:
                        time.sleep(delay_ms / 1000.0)
                api.post_message(current_target, up, 0, last_lp)
                self._update_pointer(session, last_x, last_y, action="drag", down=False, press=False)
            except Exception:
                # Release the pressed button on the last valid target before propagating.
                try:
                    api.post_message(current_target, up, 0, last_lp)
                except Exception:
                    pass
                self._update_pointer(session, last_x, last_y, action="drag", down=False, press=False)
                raise
            after = self._after_action(session)
            result: dict[str, Any] = {
                "ok": True,
                "method": "win32_post_message",
                "verified": "unverified",
                "session_id": session.session_id,
                "share_id": session.session_id,
                "button": button,
                "from": [start[0], start[1]],
                "to": [end[0], end[1]],
                "steps": int(steps_count),
                "duration_ms": round(duration, 1),
                "hold_ms": int(hold),
                "limitations": list(limitations) or list(vdd_input.POSTED_MOUSE_LIMITATIONS),
                **after,
            }
            note = (
                "Posted left/right/middle-button drag sequence (down, segmented moves with MK_* flags, up) "
                "to the same top-level window on the virtual desktop; the app decides how to respond (unverified)."
            )
            if notes:
                note += " " + " ".join(notes)
            if after.get("yielded_after"):
                note += " AI now yields on the virtual desktop; inspect the state reason and Snapshot again."
            result["note"] = note
            return result

    @staticmethod
    def _is_edit_class(cls: str) -> bool:
        lower = str(cls or "").lower()
        return lower in {"edit", "richedit20w", "richedit50w"} or lower.startswith("richedit")

    @staticmethod
    def _is_ctrl_a_press_shortcut(spec: Any, *, repeat: int, hold_ms: int) -> bool:
        if int(repeat) != 1 or int(hold_ms) != 0:
            return False
        if str(getattr(getattr(spec, "key", None), "name", "")) != "a":
            return False
        names = [str(getattr(modifier, "name", "")) for modifier in list(getattr(spec, "modifiers", []) or [])]
        return len(names) == 1 and names[0] in {"ctrl", "lctrl", "rctrl"}

    @staticmethod
    def _normalize_text(value: Any) -> str:
        return str(value or "").replace("\r\n", "\n").replace("\r", "\n")

    @staticmethod
    def _utf16_len(value: Any) -> int:
        return len(str(value or "").encode("utf-16-le", errors="surrogatepass")) // 2

    @classmethod
    def _utf16_slice(cls, value: str, start: int, end: int | None = None) -> str:
        data = str(value).encode("utf-16-le", errors="surrogatepass")
        total = len(data) // 2
        s = max(0, min(total, int(start)))
        e = total if end is None else max(s, min(total, int(end)))
        return data[s * 2 : e * 2].decode("utf-16-le", errors="surrogatepass")

    @classmethod
    def _expected_after_insert_variants(cls, current: str, sel: tuple[int, int], inserted: str) -> list[tuple[str, tuple[int, int]]]:
        """Expected normalized read-back variants.

        Standard EDIT selection indices count the display text (CRLF as two UTF-16
        units) while RichEditD2DPT counts a paragraph break as one internal unit
        (WM_GETTEXT expands it to CRLF).  Accept either mapping so verification is
        exact for both control families.
        """
        s, e = int(sel[0]), int(sel[1])
        if e < s:
            s, e = e, s
        inserted_norm = str(inserted).replace("\r\n", "\n").replace("\r", "\n")
        bases = [str(current or "")]
        normalized_current = cls._normalize_text(current or "")
        if normalized_current != bases[0]:
            bases.append(normalized_current)
        variants: list[tuple[str, tuple[int, int]]] = []
        seen: set[str] = set()
        for base in bases:
            before = cls._utf16_slice(base, 0, s)
            after = cls._utf16_slice(base, e, None)
            expected = cls._normalize_text(before + inserted_norm + after)
            caret = (s + cls._utf16_len(inserted), s + cls._utf16_len(inserted))
            if expected not in seen:
                seen.add(expected)
                variants.append((expected, caret))
        return variants

    @classmethod
    def _expected_after_insert(cls, current: str, sel: tuple[int, int], inserted: str) -> tuple[str, tuple[int, int]]:
        return cls._expected_after_insert_variants(current, sel, inserted)[0]

    def _resolve_focus_target_locked(self, session: VirtualDesktopSession, *, x: int | None = None, y: int | None = None) -> int:
        if x is not None and y is not None:
            target = self._target_at(session, int(x), int(y))
            session.focus_hwnd = int(target)
            return int(target)
        candidate = int(session.focus_hwnd or 0)
        if candidate and api.is_window(candidate):
            try:
                target = self._resolve_window_on_desktop(session, f"win-{candidate:x}")
                session.focus_hwnd = int(target)
                return int(target)
            except WMISError:
                pass
        display_rect = self._display_rect_tuple(session)
        if display_rect is not None:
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
                    if not self._window_intersects_display(rect, display_rect):
                        continue
                    session.focus_hwnd = int(hwnd)
                    return int(hwnd)
                except Exception:
                    continue
        raise WMISError(
            WINDOW_NOT_FOUND,
            "No target window on the virtual desktop for keyboard input.",
            hint="Pass loc/label/window_id, or Click/Type into a window first so it becomes the focus target.",
        )

    def _post_key(self, target: int, spec: Any, *, is_up: bool, repeat: int = 1) -> bool:
        from windows_mcp_isolated.controller import vdd_input

        lparam = vdd_input.key_lparam(spec.vk, spec.extended, is_up, repeat)
        msg = api.WM_KEYUP if is_up else api.WM_KEYDOWN
        return bool(api.post_message(target, msg, spec.vk, lparam))

    def _thread_state_preflight_locked(self, session: VirtualDesktopSession, target: int) -> int:
        """Validate that ``target`` may receive transient target-thread keyboard state."""
        target = int(target)
        if not api.is_window(target):
            raise WMISError(WINDOW_NOT_FOUND, "The target window no longer exists on the virtual desktop.")
        root = int(api.get_ancestor(target, api.GA_ROOT) or target)
        cls = str(api.get_class_name(target) or "")
        root_cls = str(api.get_class_name(root) or "")
        if cls in SHELL_WINDOW_CLASSES or root_cls in SHELL_WINDOW_CLASSES:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "Thread-state shortcuts refuse shell/system windows.",
                details={"target_hwnd": target, "target_class": cls, "root_class": root_cls},
            )
        try:
            visible = bool(api.is_window_visible(root))
            iconic = bool(api.is_iconic(root))
            cloaked = bool(api.is_window_cloaked(root))
        except Exception as exc:  # noqa: BLE001
            raise WMISError(UNSUPPORTED_INTERACTION, f"Could not inspect the target window: {exc}") from exc
        if not visible or iconic or cloaked:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "Thread-state shortcuts require a visible, non-minimized target window on the virtual desktop.",
                details={"target_hwnd": target, "visible": visible, "iconic": iconic, "cloaked": cloaked},
            )
        display_rect = self._display_rect_tuple(session)
        if display_rect is None:
            raise WMISError(UNSUPPORTED_INTERACTION, "The shared virtual display is no longer available.")
        try:
            rect = api.get_window_rect(root)
            on_display = self._window_intersects_display(rect, display_rect)
        except Exception:
            on_display = False
        if not on_display:
            raise WMISError(
                WINDOW_NOT_FOUND,
                "The target window is not on the authorized virtual desktop.",
                details={"target_hwnd": target, "root_hwnd": root},
            )
        with self._lock:
            state = session.state
        if state != "active":
            raise WMISError(
                WINDOW_YIELDED,
                "The virtual desktop session is not active; AI yields before sending shortcuts.",
                details={"state": state, "state_reason": session.state_reason},
            )
        own_pid = int(api.kernel32.GetCurrentProcessId())
        try:
            target_pid = int(api.get_window_pid(root))
        except Exception:
            target_pid = 0
        if target_pid and target_pid == own_pid:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "Thread-state shortcuts refuse to target the controller's own process/window.",
                details={"reason": "own_process", "target_hwnd": target, "pid": target_pid},
            )
        target_tid = int(api.get_window_thread_id(target) or 0)
        current_tid = int(api.get_current_thread_id() or 0)
        if not target_tid:
            raise WMISError(UNSUPPORTED_INTERACTION, "Could not resolve the target window's GUI thread.")
        if current_tid and target_tid == current_tid:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "The target window belongs to the controller thread; thread-state shortcuts are refused.",
                details={"reason": "same_thread", "target_hwnd": target, "thread_id": target_tid},
            )
        fg = int(api.get_foreground_window() or 0)
        if fg:
            try:
                fg_root = int(api.get_ancestor(fg, api.GA_ROOT) or fg)
                fg_pid = int(api.get_window_pid(fg_root))
                fg_tid = int(api.get_window_thread_id(fg_root) or 0)
            except Exception:
                fg_root, fg_pid, fg_tid = 0, 0, 0
            if fg_root == root or (target_pid and fg_pid == target_pid) or (target_tid and fg_tid == target_tid):
                raise WMISError(
                    WINDOW_YIELDED,
                    "The target window/process currently owns the physical foreground; AI yields rather than "
                    "changing its thread keyboard state.",
                    hint="Bring another window to the foreground (or wait until the target leaves the foreground) and retry.",
                    details={
                        "reasons": ["target_foreground"],
                        "target_hwnd": target,
                        "root_hwnd": root,
                        "foreground_hwnd": fg,
                        "foreground_pid": fg_pid,
                        "target_pid": target_pid,
                    },
                )
        try:
            age = api.get_last_input_age_ms()
        except Exception:
            age = None
        idle_ms = max(1, int(getattr(self.settings, "shared_yield_idle_ms", 500) or 500))
        if age is not None and int(age) < idle_ms:
            raise WMISError(
                WINDOW_YIELDED,
                "The user was physically active recently; AI yields before changing the target thread's keyboard state.",
                hint="Retry after the user has been idle briefly, or use method='posted' explicitly if appropriate.",
                details={
                    "reasons": ["user_input_recent"],
                    "last_input_age_ms": int(age),
                    "yield_idle_ms": idle_ms,
                    "target_hwnd": target,
                },
            )
        return root

    def _send_shortcut_locked(
        self,
        session: VirtualDesktopSession,
        target: int,
        spec: Any,
        *,
        action: str = "press",
        repeat: int = 1,
        hold_ms: int = 0,
        method: str = "posted",
        meta: dict[str, Any] | None = None,
    ) -> list[str]:
        if method == vdd_keyboard.THREAD_STATE_METHOD:
            if action != "press":
                raise WMISError(
                    UNSUPPORTED_INTERACTION,
                    "method='thread_state' supports action='press' only; use method='posted' for held action='down'/'up'.",
                    details={"action": action, "method": method},
                )
            self._thread_state_preflight_locked(session, target)
            try:
                info = vdd_keyboard.send_thread_state_shortcut(
                    int(target),
                    spec,
                    repeat=max(1, int(repeat)),
                    hold_ms=max(0, int(hold_ms)),
                )
            except vdd_keyboard.ThreadStateKeyboardError as exc:
                details = {"reason": exc.reason, **exc.details, "method": method}
                raise WMISError(UNSUPPORTED_INTERACTION, str(exc), details=details) from exc
            # Classic Win32 EDIT controls do not implement Ctrl+A natively; after the
            # transient keyboard delivery, complement only that standard text-control
            # select-all case with EM_SETSEL (read back and reported explicitly).
            try:
                cls = str(api.get_class_name(target) or "")
                if self._is_edit_class(cls) and self._is_ctrl_a_press_shortcut(spec, repeat=repeat, hold_ms=hold_ms):
                    text = api.get_control_text(target, timeout_ms=500)
                    total = self._utf16_len(text) if text is not None else None
                    sel = api.get_edit_selection(target, timeout_ms=500)
                    fallback = False
                    verified = bool(sel == (0, total)) if total is not None and sel is not None else None
                    if total is not None and sel != (0, total):
                        result_setsel = api.send_message_timeout(target, api.EM_SETSEL, 0, -1, timeout_ms=500)
                        after = api.get_edit_selection(target, timeout_ms=500)
                        fallback = True
                        verified = bool(result_setsel is not None and after == (0, total))
                        info["text_select_all_fallback"] = fallback
                        info["text_select_all_verified"] = verified
                        info["text_select_all_length"] = int(total)
                        info["text_select_all_selection"] = list(after) if after is not None else None
                    else:
                        info["text_select_all_fallback"] = False
                        info["text_select_all_verified"] = verified
            except Exception:
                pass
            if meta is not None:
                meta.update(info)
            return sorted(session.pressed_keys)
        if method != vdd_keyboard.POSTED_METHOD:
            raise WMISError(INVALID_ARGUMENT, f"Unsupported shortcut method: {method!r}")
        modifiers = list(spec.modifiers)
        main = spec.key
        if action == "up":
            self._post_key(target, main, is_up=True, repeat=1)
            for modifier in reversed(modifiers):
                self._post_key(target, modifier, is_up=True, repeat=1)
            names = {modifier.name for modifier in modifiers} | {main.name}
            with self._lock:
                session.pressed_keys -= names
            return sorted(session.pressed_keys)
        if action == "down":
            count = max(1, int(repeat))
            for modifier in modifiers:
                self._post_key(target, modifier, is_up=False, repeat=1)
            for repeat_index in range(1, count + 1):
                self._post_key(target, main, is_up=False, repeat=repeat_index if count > 1 else 1)
            with self._lock:
                session.pressed_keys |= {modifier.name for modifier in modifiers} | {main.name}
            return sorted(session.pressed_keys)
        for modifier in modifiers:
            self._post_key(target, modifier, is_up=False, repeat=1)
        if hold_ms > 0:
            self._post_key(target, main, is_up=False, repeat=1)
            remaining = int(hold_ms) / 1000.0
            repeat_count = 2
            while remaining > 0:
                chunk = min(0.04, remaining)
                time.sleep(chunk)
                remaining -= chunk
                if remaining > 0.0001:
                    self._post_key(target, main, is_up=False, repeat=repeat_count)
                    repeat_count += 1
        else:
            repeat_total = max(1, int(repeat))
            for repeat_index in range(1, repeat_total + 1):
                self._post_key(target, main, is_up=False, repeat=repeat_index if repeat_total > 1 else 1)
        self._post_key(target, main, is_up=True, repeat=1)
        for modifier in reversed(modifiers):
            self._post_key(target, modifier, is_up=True, repeat=1)
        return sorted(session.pressed_keys)

    def _type_into_target_locked(
        self,
        session: VirtualDesktopSession,
        target: int,
        text: str,
        *,
        clear: bool = False,
        caret_position: str = "idle",
        press_enter: bool = False,
        mode: str = "insert",
        interval_ms: int = 0,
    ) -> dict[str, Any]:
        from windows_mcp_isolated.controller import vdd_input

        cls = str(api.get_class_name(target) or "")
        is_edit = self._is_edit_class(cls)
        if is_edit:
            current = api.get_control_text(target, timeout_ms=800)
            if current is None:
                raise WMISError(
                    UNSUPPORTED_INTERACTION,
                    "Could not read the shared text control's current value; direct insertion cannot be verified.",
                )
            length_before = len(current)
            inserted_edit = vdd_input.normalize_edit_text(str(text))
            sel_before = api.get_edit_selection(target)
            notes: list[str] = []
            if clear:
                api.send_message_timeout(target, api.EM_SETSEL, 0, -1, timeout_ms=800)
                replaced = api.send_message_string(target, api.EM_REPLACESEL, 0, "", timeout_ms=1000)
                if replaced is None:
                    raise WMISError(UNSUPPORTED_INTERACTION, "EM_REPLACESEL(clear) was rejected or timed out.")
                current_for_expected = ""
                sel = (0, 0)
            else:
                current_for_expected = current
                if caret_position == "start":
                    api.send_message_timeout(target, api.EM_SETSEL, 0, 0, timeout_ms=800)
                    sel = (0, 0)
                elif caret_position == "end":
                    length_units = self._utf16_len(current)
                    api.send_message_timeout(target, api.EM_SETSEL, length_units, length_units, timeout_ms=800)
                    sel = (length_units, length_units)
                else:
                    if sel_before is not None:
                        sel = (int(sel_before[0]), int(sel_before[1]))
                    else:
                        end_units = self._utf16_len(current)
                        sel = (end_units, end_units)
                        notes.append("EM_GETSEL was unavailable; assumed the caret was at the end for verification.")
            expected_variants = self._expected_after_insert_variants(current_for_expected, sel, inserted_edit)
            expected_text, expected_caret = expected_variants[0]
            if mode == "insert":
                method = "em_replacesel"
                result = api.send_message_string(target, api.EM_REPLACESEL, 0, inserted_edit, timeout_ms=1000)
                if result is None:
                    raise WMISError(
                        UNSUPPORTED_INTERACTION,
                        "EM_REPLACESEL was rejected or timed out; no WM_SETTEXT fallback is used for direct typing.",
                    )
            else:
                method = "post_wm_char"
                for unit in vdd_input.iter_utf16_units(inserted_edit):
                    api.post_message(target, api.WM_CHAR, unit, 1)
                    if interval_ms > 0:
                        time.sleep(int(interval_ms) / 1000.0)
            if press_enter:
                self._send_shortcut_locked(session, target, vdd_input.parse_shortcut("enter"), action="press")
                expected_variants = [
                    (expected + "\n", (caret[0] + 2, caret[1] + 2))
                    for expected, caret in expected_variants
                ]
                expected_text, expected_caret = expected_variants[0]
            expected_set = {expected for expected, _caret in expected_variants}
            deadline = time.monotonic() + (0.5 if (method == "post_wm_char" or press_enter) else 0.0)
            readback = api.get_control_text(target, timeout_ms=800)
            readback_norm = self._normalize_text(readback or "")
            while readback_norm not in expected_set and time.monotonic() < deadline:
                time.sleep(0.02)
                readback = api.get_control_text(target, timeout_ms=800)
                readback_norm = self._normalize_text(readback or "")
            if readback is None or readback_norm not in expected_set:
                raise WMISError(
                    INPUT_NOT_VERIFIED,
                    "Read-back after direct text insertion did not match the expected text.",
                    details={
                        "method": method,
                        "target_class": cls,
                        "expected_length": len(expected_text),
                        "readback_length": len(readback_norm) if readback is not None else None,
                        "expected_preview": expected_text[:200],
                        "readback_preview": (readback or "")[:200],
                    },
                )
            caret_after = api.get_edit_selection(target)
            if caret_after is None:
                caret_after = expected_caret
            return {
                "ok": True,
                "method": method,
                "verified": "readback",
                "target_class": cls,
                "mode": mode,
                "caret_before": list(sel_before) if sel_before is not None and not clear else None,
                "caret_after": [int(caret_after[0]), int(caret_after[1])],
                "length_before": int(length_before),
                "length_after": len(readback),
                "note": " ".join(notes),
            }
        if clear:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "clear=True requires a standard text control (EDIT/RichEdit) on the virtual desktop.",
            )
        if caret_position != "idle":
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "caret_position is only supported for standard text controls (EDIT/RichEdit) on the virtual desktop.",
            )
        stream = str(text).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r")
        for unit in vdd_input.iter_utf16_units(stream):
            api.post_message(target, api.WM_CHAR, unit, 1)
            if interval_ms > 0:
                time.sleep(int(interval_ms) / 1000.0)
        if press_enter:
            self._send_shortcut_locked(session, target, vdd_input.parse_shortcut("enter"), action="press")
        return {
            "ok": True,
            "method": "post_wm_char",
            "verified": "unverifiable",
            "target_class": cls,
            "mode": mode,
            "caret_before": None,
            "caret_after": None,
            "length_before": None,
            "length_after": None,
            "note": (
                "Non-text/custom control: posted WM_CHAR per UTF-16 code unit; custom-drawn/Chromium UI may ignore "
                "posted characters. Result is unverified; confirm with Snapshot. WM_SETTEXT is never used."
            ),
        }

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
        mode: str = "insert",
        interval_ms: int = 0,
    ) -> dict[str, Any]:
        if caret_position not in {"start", "idle", "end"}:
            raise ValueError("caret_position must be 'start', 'idle' or 'end'")
        if mode not in {"insert", "char"}:
            raise ValueError("mode must be 'insert' or 'char'")
        if interval_ms < 0 or interval_ms > 1000:
            raise ValueError("interval_ms must be between 0 and 1000")
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            self._update_pointer(session, int(x), int(y), action="type", down=False, press=False)
            target = self._target_at(session, int(x), int(y))
            session.focus_hwnd = int(target)
            body = self._type_into_target_locked(
                session,
                target,
                text,
                clear=clear,
                caret_position=caret_position,
                press_enter=press_enter,
                mode=mode,
                interval_ms=int(interval_ms),
            )
            after = self._after_action(session)
            result: dict[str, Any] = {
                "ok": True,
                "session_id": session.session_id,
                "share_id": session.session_id,
                **body,
                **after,
            }
            if after.get("yielded_after"):
                tail = " AI now yields; inspect the state reason and Snapshot again."
                result["note"] = (str(result.get("note") or "") + tail).strip()
            return result

    def key(
        self,
        session_id: str,
        shortcut: str,
        *,
        action: str = "press",
        repeat: int = 1,
        hold_ms: int = 0,
        x: int | None = None,
        y: int | None = None,
        window_id: str | None = None,
        method: str = "auto",
    ) -> dict[str, Any]:
        from windows_mcp_isolated.controller import vdd_input

        if action not in {"press", "down", "up"}:
            raise ValueError("action must be 'press', 'down' or 'up'")
        requested_method = str(method or "").strip().lower()
        if requested_method not in vdd_keyboard.SUPPORTED_SHORTCUT_METHODS:
            raise WMISError(
                INVALID_ARGUMENT,
                "method must be 'auto', 'posted' or 'thread_state' in Shortcut(target='vdd').",
                details={"method": method, "supported_methods": list(vdd_keyboard.SUPPORTED_SHORTCUT_METHODS)},
            )
        if requested_method == vdd_keyboard.THREAD_STATE_METHOD and action != "press":
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "method='thread_state' supports action='press' only; use method='posted' for held action='down'/'up'.",
                details={"action": action, "method": requested_method},
            )
        try:
            repeat_int = int(repeat)
            hold_int = int(hold_ms or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("repeat and hold_ms must be integers") from exc
        if repeat_int < 1:
            raise ValueError("repeat must be a positive integer")
        if hold_int < 0 or hold_int > 60000:
            raise ValueError("hold_ms must be between 0 and 60000")
        if repeat_int > 1 and hold_int > 0:
            raise WMISError(INVALID_ARGUMENT, "repeat (>1) and hold_ms are mutually exclusive in Shortcut(target='vdd').")
        if action == "up" and (repeat_int > 1 or hold_int > 0):
            raise WMISError(INVALID_ARGUMENT, "repeat/hold_ms are not valid with action='up'.")
        spec = vdd_input.parse_shortcut(shortcut)
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            if x is not None and y is not None:
                target = self._resolve_focus_target_locked(session, x=int(x), y=int(y))
                self._update_pointer(session, int(x), int(y), action="key", down=False, press=False)
            else:
                if window_id:
                    target = self._resolve_window_on_desktop(session, str(window_id))
                    session.focus_hwnd = int(target)
                else:
                    target = self._resolve_focus_target_locked(session)
                pointer = dict(session.pointer or {})
                if pointer.get("visible"):
                    px, py = int(pointer.get("x") or 0), int(pointer.get("y") or 0)
                else:
                    try:
                        rect = api.get_window_rect(target)
                        px, py = (int(rect.left) + int(rect.right)) // 2, (int(rect.top) + int(rect.bottom)) // 2
                    except Exception:
                        px, py = int(pointer.get("x") or 0), int(pointer.get("y") or 0)
                self._update_pointer(session, px, py, action="key", down=False, press=False)
            cls = str(api.get_class_name(target) or "")
            root = int(api.get_ancestor(target, api.GA_ROOT) or target)
            root_class = str(api.get_class_name(root) or "")
            try:
                actual_method = vdd_keyboard.resolve_shortcut_method(
                    requested_method,
                    action=action,
                    class_names=[cls, root_class],
                    has_modifiers=bool(spec.modifiers),
                )
            except ValueError as exc:
                raise WMISError(INVALID_ARGUMENT, str(exc)) from exc
            meta: dict[str, Any] = {}
            fallback_reason: str | None = None
            try:
                pressed = self._send_shortcut_locked(
                    session,
                    target,
                    spec,
                    action=action,
                    repeat=repeat_int,
                    hold_ms=hold_int,
                    method=actual_method,
                    meta=meta,
                )
            except WMISError as exc:
                # auto tries thread_state first; on a real failure fall back to
                # posted and report it honestly. WINDOW_YIELDED must propagate.
                if (
                    requested_method == vdd_keyboard.AUTO_METHOD
                    and actual_method == vdd_keyboard.THREAD_STATE_METHOD
                    and exc.code != WINDOW_YIELDED
                ):
                    detail_reason = str((exc.details or {}).get("reason") or "")
                    fallback_reason = f"{exc.code}:{detail_reason}" if detail_reason else str(exc.code)
                    actual_method = vdd_keyboard.POSTED_METHOD
                    meta = {}
                    pressed = self._send_shortcut_locked(
                        session,
                        target,
                        spec,
                        action=action,
                        repeat=repeat_int,
                        hold_ms=hold_int,
                        method=actual_method,
                        meta=meta,
                    )
                else:
                    raise
            after = self._after_action(session)
            if actual_method == vdd_keyboard.THREAD_STATE_METHOD:
                note = (
                    f"Transient target-thread keyboard state shortcut {shortcut!r} ({action}, repeat={repeat_int}, "
                    f"hold_ms={hold_int}) to the authorized VDD window via AttachThreadInput + transient target focus + "
                    "SetKeyboardState + synchronous SendMessageTimeoutW WM_KEYDOWN/WM_KEYUP. Modifier high bits "
                    "(Ctrl/Shift/Alt/Win, generic and left/right) were set only in the target thread's input queue and "
                    "restored afterwards; no physical input, foreground activation, UIA write or system clipboard was "
                    "used. This only satisfies apps that consult GetKeyState/thread keyboard state; GetAsyncKeyState, "
                    "DirectInput/Raw Input/games/anti-cheat programs may ignore the sequence (result remains unverified)."
                )
                if not meta.get("focus_restored", True):
                    note += " Warning: the target thread's previous focus/active window could not be fully restored."
                if meta.get("focus_redirect_failed"):
                    if meta.get("focus_message_sent"):
                        note += (
                            " Win32 transient focus could not be established in the target thread, so a synthetic "
                            "WM_SETFOCUS message was delivered to the target window before the key sequence (works for "
                            "Qt-style message-loop widgets such as WeChat; foreground is not activated)."
                        )
                    else:
                        note += (
                            " Transient focus could not be established in the target thread, so the shortcut was delivered "
                            "without focus redirection (works for apps that read GetKeyState in their own message loop, "
                            "such as Qt; apps requiring focus may ignore the sequence)."
                        )
                limitations = list(vdd_keyboard.THREAD_STATE_KEY_LIMITATIONS)
                if meta.get("focus_redirect_failed"):
                    if meta.get("focus_message_sent"):
                        limitations.append(
                            "transient target focus could not be established via SetFocus; a synthetic WM_SETFOCUS "
                            "message was delivered so message-loop widgets may honor the shortcut (result remains unverified)"
                        )
                    else:
                        limitations.append(
                            "transient target focus could not be established; delivered without focus redirection "
                            "(apps that require focus may ignore the shortcut)"
                        )
                if meta.get("text_select_all_fallback"):
                    note += (
                        " The target is a standard EDIT/RichEdit control: after the transient Ctrl+A delivery "
                        "the select-all command was complemented with synchronous EM_SETSEL and read back "
                        f"(verified={bool(meta.get('text_select_all_verified'))})."
                    )
                    if not meta.get("text_select_all_verified", True):
                        limitations.append("text select-all readback did not confirm the full selection; inspect the control")
                if not meta.get("focus_restored", True):
                    limitations.append("target thread focus could not be fully restored; inspect the window state")
                input_model = vdd_keyboard.THREAD_STATE_INPUT_MODEL
            else:
                note = (
                    f"Posted WM_KEYDOWN/WM_KEYUP sequence for {shortcut!r} ({action}) with VK/scan-code/extended lParams to "
                    f"the focused window on the virtual desktop. Plain keys/arrows/Backspace/Enter work in standard controls, "
                    "but posted messages do not update the target thread's GetKeyState modifier state (verified: modifier "
                    "GetKeyState stays false), so Ctrl/Shift/Alt shortcuts may be ignored or treated as plain keys. "
                    "DirectInput/Raw Input/games/anti-cheat programs may ignore posted key messages and are not supported."
                )
                limitations = list(vdd_input.POSTED_KEY_LIMITATIONS)
                if fallback_reason:
                    note += f" Auto fell back from thread_state to posted ({fallback_reason})."
                    limitations.append(f"auto fell back from thread_state to posted: {fallback_reason}")
                input_model = vdd_keyboard.POSTED_INPUT_MODEL
            if action == "up":
                note += " Tolerant action='up': key-up messages were posted even if the key was not recorded as pressed."
            result: dict[str, Any] = {
                "ok": True,
                "method": actual_method,
                "requested_method": requested_method,
                "fallback_reason": fallback_reason,
                "transport": "send_message_timeout" if actual_method == vdd_keyboard.THREAD_STATE_METHOD else vdd_keyboard.POSTED_TRANSPORT,
                "verified": "unverified",
                "input_model": input_model,
                "keyboard_state_applied": bool(meta.get("keyboard_state_applied", False)),
                "keyboard_state_restored": bool(meta.get("keyboard_state_restored", False)),
                "focus_redirected": bool(meta.get("focus_redirected", False)),
                "focus_redirect_failed": bool(meta.get("focus_redirect_failed", False)),
                "focus_message_sent": bool(meta.get("focus_message_sent", False)),
                "focus_restored": bool(meta.get("focus_restored", False)) if actual_method == vdd_keyboard.THREAD_STATE_METHOD else True,
                "text_select_all_fallback": bool(meta.get("text_select_all_fallback", False)),
                "text_select_all_verified": meta.get("text_select_all_verified"),
                "shortcut": shortcut,
                "action": action,
                "repeat": int(repeat_int),
                "hold_ms": int(hold_int),
                "session_id": session.session_id,
                "share_id": session.session_id,
                "target_hwnd": int(target),
                "target_class": cls,
                "pressed_keys": pressed,
                "limitations": limitations,
                "note": note,
                **after,
            }
            if after.get("yielded_after"):
                result["note"] += " AI now yields on the virtual desktop; inspect the state reason and Snapshot again."
            return result

    def clipboard_get(self, session_id: str) -> dict[str, Any]:
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=False)
            with self._lock:
                text = session.clipboard_text
            return {
                "ok": True,
                "session_id": session.session_id,
                "share_id": session.session_id,
                "text": text,
                "length": len(text),
                "clipboard_mode": "private",
                "system_clipboard_untouched": True,
            }

    def clipboard_set(self, session_id: str, text: str) -> dict[str, Any]:
        value = str(text)
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            with self._lock:
                session.clipboard_text = value
            preview = value[:100] + ("..." if len(value) > 100 else "")
            return {
                "ok": True,
                "session_id": session.session_id,
                "share_id": session.session_id,
                "length": len(value),
                "preview": preview,
                "clipboard_mode": "private",
                "system_clipboard_untouched": True,
            }

    def clipboard_paste(
        self,
        session_id: str,
        x: int | None = None,
        y: int | None = None,
        *,
        clear: bool = False,
        caret_position: str = "idle",
    ) -> dict[str, Any]:
        if caret_position not in {"start", "idle", "end"}:
            raise ValueError("caret_position must be 'start', 'idle' or 'end'")
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            text = str(session.clipboard_text or "")
            if x is not None and y is not None:
                target = self._target_at(session, int(x), int(y))
                session.focus_hwnd = int(target)
                self._update_pointer(session, int(x), int(y), action="type", down=False, press=False)
            else:
                target = self._resolve_focus_target_locked(session)
            if not text:
                after = self._after_action(session)
                return {
                    "ok": True,
                    "method": "noop",
                    "verified": "readback",
                    "pasted_chars": 0,
                    "session_id": session.session_id,
                    "share_id": session.session_id,
                    "target_class": str(api.get_class_name(target) or ""),
                    "clipboard_mode": "private",
                    "system_clipboard_untouched": True,
                    "note": "VDD private clipboard is empty; nothing was pasted.",
                    **after,
                }
            body = self._type_into_target_locked(
                session,
                target,
                text,
                clear=clear,
                caret_position=caret_position,
                press_enter=False,
                mode="insert",
                interval_ms=0,
            )
            after = self._after_action(session)
            priv_note = (
                "VDD private clipboard insertion (text-insert semantics; it does not trigger app-level Ctrl+V "
                "logic and never touches the system clipboard)."
            )
            note = (str(body.get("note") or "") + " " + priv_note).strip()
            result: dict[str, Any] = {
                "ok": True,
                "session_id": session.session_id,
                "share_id": session.session_id,
                "pasted_chars": len(text),
                "clipboard_mode": "private",
                "system_clipboard_untouched": True,
                **body,
                **after,
            }
            result["note"] = note
            if after.get("yielded_after"):
                result["note"] += " AI now yields; inspect the state reason and Snapshot again."
            return result

    def paste_with_system_clipboard(
        self,
        session_id: str,
        x: int | None = None,
        y: int | None = None,
        *,
        clear: bool = False,
        caret_position: str = "idle",
    ) -> dict[str, Any]:
        """Explicit opt-in: briefly put the VDD private clipboard text on the Windows
        clipboard, paste with WM_PASTE / posted Ctrl+V, then always restore the old text."""
        if caret_position not in {"start", "idle", "end"}:
            raise ValueError("caret_position must be 'start', 'idle' or 'end'")
        with self._op_lock:
            session = self._get_session(session_id)
            self._require_active(session, mutating=True)
            text = str(session.clipboard_text or "")
            if x is not None and y is not None:
                target = self._target_at(session, int(x), int(y))
                session.focus_hwnd = int(target)
                self._update_pointer(session, int(x), int(y), action="type", down=False, press=False)
            else:
                target = self._resolve_focus_target_locked(session)
            cls = str(api.get_class_name(target) or "")
            is_edit = self._is_edit_class(cls)
            if x is None or y is None:
                pointer = dict(session.pointer or {})
                if pointer.get("visible"):
                    px, py = int(pointer.get("x") or 0), int(pointer.get("y") or 0)
                else:
                    try:
                        rect = api.get_window_rect(target)
                        px, py = (int(rect.left) + int(rect.right)) // 2, (int(rect.top) + int(rect.bottom)) // 2
                    except Exception:
                        px, py = 0, 0
                self._update_pointer(session, px, py, action="type", down=False, press=False)
            if not text:
                after = self._after_action(session)
                return {
                    "ok": True,
                    "method": "noop",
                    "verified": "readback",
                    "pasted_chars": 0,
                    "session_id": session.session_id,
                    "share_id": session.session_id,
                    "target_class": cls,
                    "clipboard_mode": "system_temporary",
                    "restored": True,
                    "note": "VDD private clipboard is empty; the system clipboard was not touched.",
                    **after,
                }
            import windows_mcp_isolated.controller.system_clipboard as sysclip

            snapshot = sysclip.snapshot_clipboard()
            restored_ok = False
            body: dict[str, Any] | None = None
            try:
                if not sysclip.set_clipboard_text(text):
                    raise RuntimeError("Could not write the temporary text to the Windows clipboard.")
                if is_edit:
                    current = api.get_control_text(target, timeout_ms=800)
                    if current is None:
                        raise WMISError(UNSUPPORTED_INTERACTION, "Could not read the shared text control's current value.")
                    length_before = len(current)
                    sel_before = api.get_edit_selection(target)
                    if clear:
                        api.send_message_timeout(target, api.EM_SETSEL, 0, -1, timeout_ms=800)
                        current_for_expected = ""
                        sel = (0, 0)
                    else:
                        current_for_expected = current
                        if caret_position == "start":
                            api.send_message_timeout(target, api.EM_SETSEL, 0, 0, timeout_ms=800)
                            sel = (0, 0)
                        elif caret_position == "end":
                            length_units = self._utf16_len(current)
                            api.send_message_timeout(target, api.EM_SETSEL, length_units, length_units, timeout_ms=800)
                            sel = (length_units, length_units)
                        else:
                            sel = (int(sel_before[0]), int(sel_before[1])) if sel_before is not None else (self._utf16_len(current), self._utf16_len(current))
                    expected_variants = self._expected_after_insert_variants(current_for_expected, sel, text)
                    expected_text, expected_caret = expected_variants[0]
                    expected_set = {expected for expected, _caret in expected_variants}
                    pasted = api.send_message_timeout(target, 0x0302, 0, 0, timeout_ms=1000)  # WM_PASTE
                    if pasted is None:
                        raise WMISError(UNSUPPORTED_INTERACTION, "WM_PASTE was rejected or timed out.")
                    deadline = time.monotonic() + 0.6
                    readback = api.get_control_text(target, timeout_ms=800)
                    readback_norm = self._normalize_text(readback or "")
                    while readback_norm not in expected_set and time.monotonic() < deadline:
                        time.sleep(0.02)
                        readback = api.get_control_text(target, timeout_ms=800)
                        readback_norm = self._normalize_text(readback or "")
                    if readback is None or readback_norm not in expected_set:
                        raise WMISError(
                            INPUT_NOT_VERIFIED,
                            "Read-back after WM_PASTE did not match the expected text.",
                            details={"target_class": cls, "expected_preview": expected_text[:200], "readback_preview": (readback or "")[:200]},
                        )
                    caret_after = api.get_edit_selection(target) or expected_caret
                    body = {
                        "ok": True,
                        "method": "wm_paste",
                        "verified": "readback",
                        "target_class": cls,
                        "mode": "insert",
                        "caret_before": list(sel_before) if sel_before is not None and not clear else None,
                        "caret_after": [int(caret_after[0]), int(caret_after[1])],
                        "length_before": int(length_before),
                        "length_after": len(readback),
                        "note": "",
                    }
                else:
                    from windows_mcp_isolated.controller import vdd_input

                    self._send_shortcut_locked(session, target, vdd_input.parse_shortcut("ctrl+v"), action="press")
                    body = {
                        "ok": True,
                        "method": "ctrl_v_posted",
                        "verified": "unverifiable",
                        "target_class": cls,
                        "mode": "insert",
                        "caret_before": None,
                        "caret_after": None,
                        "length_before": None,
                        "length_after": None,
                        "note": "Non-text/custom control: posted Ctrl+V while the temporary system clipboard held the text; unverified.",
                    }
            finally:
                try:
                    restored_ok = bool(sysclip.restore_clipboard(snapshot))
                except Exception:
                    restored_ok = False
            after = self._after_action(session)
            non_text = list(snapshot.get("non_text_formats") or [])
            limitations: list[str] = []
            warning = ""
            if not restored_ok:
                warning = (
                    "WARNING: failed to restore the original Windows clipboard content; the temporary text may remain "
                    "on the system clipboard."
                )
                limitations.append("system_clipboard_restore_failed")
            if non_text:
                limitations.append("system_clipboard_non_text_formats_not_preserved")
                if restored_ok:
                    warning = (
                        "Original clipboard text was restored, but non-text clipboard formats could not be preserved "
                        "(text-only temporary clipboard mode)."
                    )
            result: dict[str, Any] = {
                **(body or {}),
                "ok": bool(restored_ok),
                "session_id": session.session_id,
                "share_id": session.session_id,
                "pasted_chars": len(text),
                "clipboard_mode": "system_temporary",
                "restored": bool(restored_ok),
                "system_clipboard_untouched": False,
                "warning": warning,
                "limitations": limitations,
                **after,
            }
            base_note = (
                "Temporarily used the Windows system clipboard with the VDD private clipboard text and restored the "
                "previous clipboard afterwards. This is the explicit opt-in mode only."
            )
            result["note"] = " ".join(part for part in (base_note, str(result.get("note") or ""), warning) if part)
            if after.get("yielded_after"):
                result["note"] += " AI now yields; inspect the state reason and Snapshot again."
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
        clicks = int(result.get("clicks") or 0)
        hold_ms = int(result.get("hold_ms") or 0)
        detail = ""
        if clicks > 0:
            detail = f" button={result.get('button', 'left')} clicks={clicks}"
            if hold_ms > 0:
                detail += f" hold_ms={hold_ms}"
        text = (
            f"Posted {result.get('method')} to virtual desktop session {result.get('session_id') or result.get('share_id')} at "
            f"screen point {result.get('screen_point')} ({detail.strip() or 'move'}; state: {state}; result: {verified})."
        )
        if result.get("limitations"):
            text += f" Limitations: {', '.join(str(item) for item in result['limitations'])}."
        if result.get("note"):
            text += f" {result['note']}"
        return text
