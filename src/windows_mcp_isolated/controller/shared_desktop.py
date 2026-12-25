"""Shared real-desktop window mode (Route 2 共享桌面 / Route 3 虚拟桌面): user-owned windows, AI borrows in background.

Design constraints (confirmed with the user):

* The real desktop, physical keyboard/mouse, foreground focus, window position and
  visibility all belong to the user. AI never activates, raises, hides, moves or
  resizes a shared window, never touches the system clipboard, and never injects
  physical input.
* Observation is read-only: PrintWindow for pixels, UI Automation read-only for
  the element tree. Input is limited to posted/sent window messages (no UIA
  Invoke/ValuePattern writes, which Phase 0 showed can pull the target to the
  foreground).
* The user must explicitly approve every share request; AI cannot approve itself.
  The user can revoke at any time; touching the shared window or using physical
  input makes AI yield automatically.
* Other windows may cover the shared window: occlusion never blocks observation
  (PrintWindow reads the window's own surface) or input (posted messages go to
  the shared window's own HWND without consulting z-order). Input only checks
  that the point lies inside the shared window's client area and descends its own
  child tree (never desktop z-order), skipping WS_EX_TRANSPARENT surfaces such as
  Chromium's Intermediate D3D Window so messages reach Chrome_WidgetWin_1 while
  classic controls (button/edit/...) still receive them.

Phase 0 experiment results that shaped this module:

* A hidden-desktop process cannot access real-desktop HWNDs at all (IsWindow
  returns false; UIA fails), so the shared logic must run in the controller
  process (default desktop) -- not in the hidden worker.
* DWMWA_CLOAK is denied (E_ACCESSDENIED) for foreign processes, so cloaking is
  not an option; shared windows stay visible on the user's desktop.
* UIA ValuePattern.SetValue on a classic Edit moved the foreground to that
  process, so UIA writes are avoided.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.errors import (
    CAPTURE_UNAVAILABLE,
    ELEMENT_NOT_FOUND,
    LABEL_NOT_FOUND,
    LABEL_STALE,
    SHARE_READ_ONLY,
    SHARE_REQUEST_NOT_FOUND,
    TIMEOUT,
    UIA_UNAVAILABLE,
    UNSUPPORTED_INTERACTION,
    WINDOW_LOST,
    WINDOW_NOT_FOUND,
    VDD_UNAVAILABLE,
    WINDOW_NOT_RENDERABLE,
    WINDOW_NOT_SHARED,
    WINDOW_YIELDED,
    WMISError,
)
from windows_mcp_isolated.controller.virtual_display import (
    VddJournal,
    journal_path,
    monitor_index_for_display,
    probe_virtual_display,
    topology_matches,
    snapshot_topology,
)
from windows_mcp_isolated.controller.window_mover import (
    WindowMoveError,
    move_window_to_display,
    restore_window,
    restore_window_records,
    save_window_state,
)
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.runtime.uia import CONTROL_TYPE_NAMES, INTERACTIVE_TYPES

logger = logging.getLogger("wmis.controller")


def ensure_controller_log(settings: Settings) -> None:
    """Attach a UTF-8 .runtime/logs/controller.log handler once per path."""
    try:
        log_dir = settings.runtime_path / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        target = (log_dir / "controller.log").resolve()
    except Exception:
        return
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler):
            try:
                if Path(handler.baseFilename).resolve() == target:
                    return
            except Exception:
                continue
    try:
        handler = logging.FileHandler(target, encoding="utf-8")
    except Exception:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    if logger.level == logging.NOTSET or logger.level > logging.INFO:
        logger.setLevel(logging.INFO)


def _add_stage(stages: dict[str, float] | None, name: str, elapsed_ms: float) -> None:
    if stages is None:
        return
    stages[name] = round(float(stages.get(name, 0.0)) + float(elapsed_ms), 1)


EXCLUDED_CANDIDATE_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow",
    "ApplicationFrameWindow",
    "ForegroundStaging",
    "MultitaskingViewFrame",
    "TaskListThumbnailWnd",
    "EdgeUiInputTopWndClass",
}

SHARED_INPUT_NOTE = (
    "Shared background mode: only posted window messages are sent; no activation, "
    "no window move/resize, no physical input, no system clipboard. Other windows may "
    "cover the shared window; observation uses PrintWindow and messages still go to "
    "the shared window (an occluded app may throttle repaint or ignore posted input)."
)

FULL_DISPLAY_INPUT_NOTE = (
    "Shared virtual-display mode (Route 3): the whole virtual display is captured and "
    "observed read-only; input is posted only to allowed windows of the approved app(s) "
    "on that virtual display (never to other processes' windows or the physical desktop). "
    "No activation of user windows, no physical input, no system clipboard."
)

SHELL_WINDOW_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow",
    "ApplicationFrameWindow",
    "ForegroundStaging",
    "MultitaskingViewFrame",
    "TaskListThumbnailWnd",
    "EdgeUiInputTopWndClass",
}

# Route names used in results/tool descriptions (unified with README/AGENTS):
# Route 1 = isolated desktop (hidden CreateDesktop worker, not this module)
# Route 2 = shared desktop (real desktop window, PrintWindow + posted messages)
# Route 3 = virtual desktop (whole VDD virtual display full-screen WGC capture; the
#           approved window and same-app popups/menus/dialogs live on it)
ROUTE_SHARED_DESKTOP = "shared-desktop"  # Route 2
ROUTE_SHARED_VDD = "shared-vdd"  # Route 3

ROUTE_NAMES = {
    ROUTE_SHARED_DESKTOP: "共享桌面 (Route 2)",
    ROUTE_SHARED_VDD: "虚拟桌面 (Route 3, VDD 整屏共享)",
}

SHARED_DESKTOP_LIMITATIONS = [
    "window-level sharing: top-level popups/menus/dialogs created as separate HWNDs by the app are not captured or clickable (content inside the same HWND still works)",
    "occluded Chromium/video windows may stop repainting and produce no new frames (PrintWindow reads the window's own surface)",
    "GPU/DRM-protected surfaces may not be capturable",
    "background input into custom-drawn windows (e.g. Qt/WeChat) is unverified and may have no effect",
    "not isolated: AI shares the user's real session, account, files and notifications",
]

SHARED_VDD_LIMITATIONS = [
    "requires the user-installed signed MttVDD virtual-display driver",
    "full virtual-display sharing: the approved window and same-app windows moved or opened on the virtual display are restored/left there on release/revoke; only the virtual display is captured (the physical primary screen is never shared)",
    "windows of other processes on the virtual display are neither captured for input routing nor clicked; posted input into IME candidate windows is not supported (candidates are visible in the full-screen frame)",
    "not isolated: AI shares the user's real session, account, files and notifications",
]


def _route_name(route: str) -> str:
    return ROUTE_NAMES.get(route, ROUTE_NAMES[ROUTE_SHARED_DESKTOP])


def _limitations_for(route: str) -> list[str]:
    return list(SHARED_VDD_LIMITATIONS if route == ROUTE_SHARED_VDD else SHARED_DESKTOP_LIMITATIONS)


@dataclass
class SharedSession:
    share_id: str
    window_id: str
    hwnd: int
    pid: int
    exe: str
    class_name: str
    title: str
    scope: str  # "observe" | "interact"
    state: str = "active"  # active | yielded | lost
    state_reason: str = ""
    created_at: float = field(default_factory=time.time)
    last_action_at: float | None = None
    rect: dict[str, int] | None = None
    labels: dict[int, dict[str, Any]] = field(default_factory=dict)
    uia_interactive: int | None = None
    # Placement/back-end state for the optional virtual-display mode.
    placement: str = "physical"  # physical | virtual
    share_mode: str = "window"  # window | virtual-display
    original_placement: dict[str, Any] | None = None
    vdd_display: dict[str, Any] | None = None
    vdd_topology_before: list[dict[str, Any]] = field(default_factory=list)
    vdd_restore_status: str = ""
    vdd_monitor_index: int = 0
    allowed_pids: set[int] = field(default_factory=set)
    root_windows: set[int] = field(default_factory=set)
    adopt_failed: set[int] = field(default_factory=set)
    baseline_pid_windows: set[int] = field(default_factory=set)
    moved_windows: list[dict[str, Any]] = field(default_factory=list)
    capture_backend: str = "printwindow"
    # Approval audit: "user_click" | "user_api" | "auto_countdown".
    approved_by: str = ""
    # Set when the effective route is Route 2 although Route 3 was preferred/requested.
    fallback_reason: str = ""
    wgc_session: Any = field(default=None, repr=False, compare=False)
    # Visible top-level windows of the same PID acknowledged at approval / last
    # Snapshot. A new one after an action means the app reacted by opening a window.
    top_windows: set[int] = field(default_factory=set)
    # Logical AI pointer in screen coordinates, updated by shared background actions.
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
            "source": "shared",
        }
    )
    def is_full_display(self) -> bool:
        return self.placement == "virtual" and self.share_mode == "virtual-display"

    def route(self) -> str:
        """Effective route: Route 3 only when placed on VDD and captured through WGC."""
        if self.placement == "virtual" and self.capture_backend in {"wgc", "wgc-monitor"}:
            return ROUTE_SHARED_VDD
        return ROUTE_SHARED_DESKTOP

    def public(self) -> dict[str, Any]:
        route = self.route()
        display = self.vdd_display or {}
        return {
            "share_id": self.share_id,
            "window_id": self.window_id,
            "exe": self.exe,
            "title": self.title,
            "class_name": self.class_name,
            "pid": self.pid,
            "scope": self.scope,
            "state": self.state,
            "state_reason": self.state_reason,
            "rect": self.rect,
            "created_at": self.created_at,
            "last_action_at": self.last_action_at,
            "uia_interactive": self.uia_interactive,
            "route": route,
            "route_name": _route_name(route),
            "limitations": _limitations_for(route),
            "fallback_reason": self.fallback_reason,
            "placement": self.placement,
            "share_mode": self.share_mode if self.placement == "virtual" else "window",
            "capture_backend": self.capture_backend,
            "display_device": str(display.get("device", "")),
            "display_rect": dict(display.get("rect") or {}),
            "allowed_pids": sorted(int(pid) for pid in self.allowed_pids),
            "root_windows": sorted(int(hwnd) for hwnd in self.root_windows),
            "moved_windows": [
                {"hwnd": int(item.get("hwnd", 0)), "pid": int(item.get("pid") or 0), "class_name": str(item.get("class_name") or "")}
                for item in self.moved_windows
            ],
            "vdd_restore_status": self.vdd_restore_status,
            "approved_by": self.approved_by,
        }


class _UiaWorker:
    """Single STA thread that owns the CUIAutomation object for shared snapshots."""

    def __init__(self) -> None:
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._ready = threading.Event()
        self._init_error: str | None = None
        self._auto: Any = None
        self._mod: Any = None
        self._thread = threading.Thread(target=self._run, name="wmis-shared-uia", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)
            import comtypes.client

            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            try:
                auto = comtypes.client.CreateObject(mod.CUIAutomation8, interface=mod.IUIAutomation2)
            except Exception:
                auto = comtypes.client.CreateObject("{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=mod.IUIAutomation)
            try:
                auto.ConnectionTimeout = 2500
                auto.TransactionTimeout = 10000
            except Exception:
                pass
            self._auto, self._mod = auto, mod
        except Exception as exc:  # noqa: BLE001
            self._init_error = f"UIAutomation unavailable: {exc}"
        self._ready.set()
        while True:
            item = self._queue.get()
            if item is None:
                break
            fn, box, event = item
            try:
                box["result"] = fn(self._auto, self._mod)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                event.set()

    def call(self, fn: Any, timeout: float) -> Any:
        if not self._ready.wait(timeout):
            raise WMISError(TIMEOUT, "UIAutomation worker did not start in time.")
        if self._init_error:
            raise WMISError(UIA_UNAVAILABLE, self._init_error)
        event = threading.Event()
        box: dict[str, Any] = {}
        self._queue.put((fn, box, event))
        if not event.wait(timeout):
            raise WMISError(TIMEOUT, "Shared-window UIA snapshot timed out.")
        if "error" in box:
            exc = box["error"]
            if isinstance(exc, WMISError):
                raise exc
            raise WMISError(UIA_UNAVAILABLE, f"Shared-window UIA snapshot failed: {exc}") from exc
        return box.get("result")


def _rect_dict(hwnd: int) -> dict[str, int]:
    return api.get_window_rect(hwnd).to_dict()


def _client_screen_rect(hwnd: int) -> tuple[int, int, int, int]:
    cr = api.get_client_rect(hwnd)
    left, top = api.client_to_screen(hwnd, 0, 0)
    return (int(left), int(top), int(left + max(0, cr.width())), int(top + max(0, cr.height())))


def _point_in_rect(x: int, y: int, rect: tuple[int, int, int, int]) -> bool:
    return rect[0] <= x < rect[2] and rect[1] <= y < rect[3]


def _same_pid_top_windows(pid: int) -> set[int]:
    """Visible, reasonably sized top-level windows of ``pid`` (occlusion-agnostic)."""
    windows: set[int] = set()
    for h in api.enum_windows():
        try:
            if not api.is_window(h) or not api.is_window_visible(h) or api.is_window_cloaked(h):
                continue
            if api.get_window_pid(h) != pid:
                continue
            rect = api.get_window_rect(h)
            if rect.width() < 80 or rect.height() < 60:
                continue
            windows.add(int(h))
        except Exception:
            continue
    return windows


WS_EX_TRANSPARENT = 0x00000020


def _child_at_point(parent: int, x: int, y: int) -> int:
    """Topmost visible, enabled, non-transparent direct child of ``parent`` containing point.

    The lookup walks ``parent``'s own children only (never the desktop z-order) and skips
    WS_EX_TRANSPARENT render surfaces such as Chromium's Intermediate D3D Window, which
    covers the whole client area but ignores posted input; messages then stay on the
    parent (Chrome_WidgetWin_1) or reach a classic child control underneath.
    """
    for child in api.enum_child_windows(parent):
        try:
            if api.get_parent(child) != parent:
                continue
            if not api.is_window(child) or not api.is_window_visible(child) or not api.is_window_enabled(child):
                continue
            if api.get_window_style(child) & WS_EX_TRANSPARENT:
                continue
            rect = api.get_window_rect(child)
            if not _point_in_rect(x, y, (rect.left, rect.top, rect.right, rect.bottom)):
                continue
            return int(child)
        except Exception:
            continue
    return 0


def _window_occluded(hwnd: int) -> bool:
    """True if another top-level window covers the shared client-area center (info only)."""
    try:
        left, top, right, bottom = _client_screen_rect(hwnd)
        if right <= left or bottom <= top:
            return False
        point = api.window_from_point((left + right) // 2, (top + bottom) // 2)
        if not point:
            return True
        root = api.get_ancestor(point, api.GA_ROOT) or point
        return root != hwnd
    except Exception:
        return False


def _uia_rect(element: Any) -> dict[str, int] | None:
    try:
        r = element.CurrentBoundingRectangle
        left, top, right, bottom = int(r.left), int(r.top), int(r.right), int(r.bottom)
        if right <= left or bottom <= top:
            return None
        return {"left": left, "top": top, "right": right, "bottom": bottom, "width": right - left, "height": bottom - top}
    except Exception:
        return None


def _safe(element: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(element, name)
    except Exception:
        return default


def _read_value(auto: Any, mod: Any, element: Any) -> str | None:
    try:
        pat = element.GetCurrentPattern(mod.UIA_ValuePatternId)
        if not pat:
            return None
        vp = pat.QueryInterface(mod.IUIAutomationValuePattern)
        value = vp.CurrentValue
        return str(value) if value is not None else ""
    except Exception:
        return None


def _snapshot_walk(
    auto: Any,
    mod: Any,
    *,
    hwnd: int,
    share_id: str,
    window_title: str,
    client_rect: tuple[int, int, int, int],
    max_nodes: int,
    timeout_s: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.5, timeout_s)
    elements: list[dict[str, Any]] = []
    scrollables: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    nodes = 0
    counter = 0
    truncated = False
    timed_out = False
    failed: list[dict[str, Any]] = []
    try:
        root = auto.ElementFromHandle(hwnd)
    except Exception as exc:  # noqa: BLE001
        return {
            "windows": [],
            "elements": [],
            "scrollables": [],
            "texts": [],
            "failed_windows": [{"share_id": share_id, "reason": str(exc)}],
            "nodes_visited": 0,
            "truncated": False,
            "timed_out": False,
        }
    if root is None:
        failed.append({"share_id": share_id, "reason": "ElementFromHandle returned null"})
        return {
            "windows": [],
            "elements": [],
            "scrollables": [],
            "texts": [],
            "failed_windows": failed,
            "nodes_visited": 0,
            "truncated": False,
            "timed_out": False,
        }
    try:
        true_condition = auto.CreateTrueCondition()
    except Exception:
        true_condition = None
    stack: list[tuple[Any, int]] = [(root, 0)]
    first = True
    while stack:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        if nodes >= max_nodes:
            truncated = True
            break
        element, depth = stack.pop()
        nodes += 1
        is_root = first
        first = False
        if depth > 10:
            continue
        offscreen = bool(_safe(element, "CurrentIsOffscreen", False))
        ctype_id = int(_safe(element, "CurrentControlType", 0) or 0)
        ctype = CONTROL_TYPE_NAMES.get(ctype_id, f"Control{ctype_id}")
        name = str(_safe(element, "CurrentName", "") or "")
        class_name = str(_safe(element, "CurrentClassName", "") or "")
        automation_id = str(_safe(element, "CurrentAutomationId", "") or "")
        enabled = bool(_safe(element, "CurrentIsEnabled", False))
        focused = bool(_safe(element, "CurrentHasKeyboardFocus", False))
        focusable = bool(_safe(element, "CurrentIsKeyboardFocusable", False))
        rect = _uia_rect(element)
        value = _read_value(auto, mod, element) if ctype in {"Edit", "ComboBox", "Document", "Spinner"} else None

        # Only client-area content is shared; title bar / system menu / chrome are the
        # user's window controls and AI must not operate them.
        in_client = False
        if rect is not None:
            cx = rect["left"] + rect["width"] // 2
            cy = rect["top"] + rect["height"] // 2
            in_client = _point_in_rect(cx, cy, client_rect) and _point_in_rect(cx, cy, (rect["left"], rect["top"], rect["right"], rect["bottom"]))
        if not is_root and rect and not offscreen and in_client and ctype not in {"TitleBar", "MenuBar", "ScrollBar", "ToolBar", "StatusBar", "Window"}:
            counter += 1
            node_id = f"{share_id}-n{counter}"
            meta: dict[str, Any] = {
                "node_id": node_id,
                "window_id": share_id,
                "window_name": window_title,
                "name": name,
                "control_type": ctype,
                "class_name": class_name,
                "automation_id": automation_id,
                "rect": rect,
                "center": [rect["left"] + rect["width"] // 2, rect["top"] + rect["height"] // 2],
                "enabled": enabled,
                "focused": focused,
                "focusable": focusable,
                "value": value,
            }
            if ctype in {"List", "Document", "Tree", "DataGrid", "Table", "Edit"} and ctype in INTERACTIVE_TYPES:
                scrollables.append(dict(meta))
            if ctype in INTERACTIVE_TYPES or focusable:
                elements.append(dict(meta))
            if value:
                texts.append({"text": value, "window_id": share_id, "window_name": window_title, "node_id": node_id, "control_type": ctype})
            elif name and ctype in {"Text", "Document", "Edit", "Button", "CheckBox", "RadioButton", "Hyperlink", "ListItem"}:
                texts.append({"text": name, "window_id": share_id, "window_name": window_title, "node_id": node_id, "control_type": ctype})

        if true_condition is not None and depth < 10:
            try:
                children = element.FindAll(mod.TreeScope_Children, true_condition)
                if children is not None:
                    for index in range(children.Length - 1, -1, -1):
                        child = children.GetElement(index)
                        if child is not None:
                            stack.append((child, depth + 1))
            except Exception:
                pass
        if nodes >= max_nodes:
            truncated = True
            break
    return {
        "windows": [],
        "elements": elements,
        "scrollables": scrollables,
        "texts": texts,
        "failed_windows": failed,
        "nodes_visited": nodes,
        "truncated": truncated,
        "timed_out": timed_out,
    }


class SharedDesktopManager:
    """Controller-side (real default desktop) manager for user-owned shared windows."""

    def __init__(self, settings: Settings, *, on_event: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.settings = settings
        api.set_dpi_awareness()
        self._lock = threading.RLock()
        # Re-entrant: evaluation of a full-display session may adopt newly opened
        # same-app windows while the caller already holds the operation lock.
        self._op_lock = threading.RLock()
        self._sessions: dict[str, SharedSession] = {}
        self._candidates: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, Any] | None = None
        self._pending_timer: threading.Timer | None = None
        self._request_counter = 0
        self._share_counter = 0
        # Asynchronous approval jobs: approve_share acknowledges immediately and the
        # migration/WGC work finishes in a background thread with source/duration audit.
        self._approval_counter = 0
        self._approvals_active: dict[str, dict[str, Any]] = {}
        self._approval_last: dict[str, Any] | None = None
        self._approving: dict[str, Any] | None = None
        self._approval_threads: list[threading.Thread] = []
        self._uia: _UiaWorker | None = None
        self._on_event = on_event
        ensure_controller_log(self.settings)
        self._vdd_journal: VddJournal | None = None
        if self.settings.vdd_mode != "off":
            self._vdd_journal = VddJournal(journal_path(self.settings))
            try:
                self._reconcile_vdd_journal()
            except Exception:
                pass

    def _journal(self) -> VddJournal:
        with self._lock:
            if self._vdd_journal is None:
                self._vdd_journal = VddJournal(journal_path(self.settings))
            return self._vdd_journal

    def _reconcile_vdd_journal(self) -> None:
        journal = self._vdd_journal
        if journal is None:
            return
        entries = journal.load()
        for entry in entries:
            share_id = str(entry.get("share_id") or "")
            records = VddJournal.window_records(entry)
            if not share_id or not records:
                journal.remove(share_id)
                continue
            results = restore_window_records(records, restore_fn=restore_window)
            failures = [res for res in results if not res.get("restored")]
            if not failures:
                journal.remove(share_id)
                self._emit_event(
                    "vdd_reconcile",
                    {
                        "share_id": share_id,
                        "restored": True,
                        "restored_count": len(results),
                        "result_summary": "restored windows from previous virtual-display move",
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
                journal.upsert({**entry, "windows": updated_records, "reconcile_failure": failures[0].get("reason", "restore_failed")})
                self._emit_event(
                    "vdd_reconcile",
                    {
                        "share_id": share_id,
                        "restored": False,
                        "failed_count": len(failures),
                        "reason": failures[0].get("reason", "restore_failed"),
                    },
                )

    def _emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        callback = self._on_event
        if callback is None:
            return
        try:
            callback(kind, payload)
        except Exception:
            pass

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
        route = str(public.get("route") or (ROUTE_SHARED_VDD if public.get("placement") == "virtual" else ROUTE_SHARED_DESKTOP))
        public["route"] = route
        public["route_name"] = _route_name(route)
        public.setdefault("will_move_window", public.get("placement") == "virtual")
        public.setdefault("will_share_full_display", public.get("placement") == "virtual")
        public.setdefault("share_mode", "virtual-display" if public.get("placement") == "virtual" else "window")
        public.setdefault("fallback_reason", "")
        public.setdefault("limitations", _limitations_for(route))
        return public

    def _uia_worker(self) -> _UiaWorker:
        with self._lock:
            if self._uia is None:
                self._uia = _UiaWorker()
            return self._uia

    # ------------------------------------------------------------------
    # Candidate discovery (real desktop, read-only)
    # ------------------------------------------------------------------
    def list_candidates(self, *, include_all: bool = False) -> list[dict[str, Any]]:
        own_pid = int(api.kernel32.GetCurrentProcessId())
        items: list[dict[str, Any]] = []
        new_map: dict[str, dict[str, Any]] = {}
        for hwnd in api.enum_windows():
            if not api.is_window(hwnd):
                continue
            try:
                if not api.is_window_visible(hwnd):
                    continue
                # Windows on another virtual desktop (Win+Tab desktop 2, cloaked=True)
                # still have a valid HWND and render through PrintWindow; background
                # posted messages reach them too, so they are valid share candidates.
                cloaked = bool(api.is_window_cloaked(hwnd))
                pid = api.get_window_pid(hwnd)
                if pid == own_pid or pid <= 0:
                    continue
                cls = api.get_class_name(hwnd)
                if cls in EXCLUDED_CANDIDATE_CLASSES:
                    continue
                minimized = api.is_iconic(hwnd)
                # Minimized windows live at the iconic (-32000) coordinates; use their
                # saved normal rect so a minimized browser (including one on another
                # virtual desktop) is still selectable as a share candidate.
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
        return [
            {k: v for k, v in item.items() if k != "hwnd"}
            for item in items
        ]

    def _candidate(self, window_id: str) -> dict[str, Any]:
        with self._lock:
            cand = self._candidates.get(window_id)
        if cand is None:
            self.list_candidates(include_all=True)
            with self._lock:
                cand = self._candidates.get(window_id)
        if cand is None:
            raise WMISError(WINDOW_NOT_FOUND, f"Window candidate {window_id!r} was not found on the user's desktop.", hint="Call ShareWindow(action='list') again and pick a current window_id.")
        if not api.is_window(cand["hwnd"]) or not api.is_window_visible(cand["hwnd"]):
            raise WMISError(WINDOW_NOT_FOUND, f"Window candidate {window_id!r} is no longer available.")
        return cand

    # ------------------------------------------------------------------
    # Requests / user approval
    # ------------------------------------------------------------------
    def request_share(
        self,
        window_id: str,
        reason: str = "",
        scope: str = "observe",
        placement: str = "auto",
    ) -> dict[str, Any]:
        scope = (scope or "observe").strip().lower()
        if scope not in {"observe", "interact"}:
            raise ValueError("scope must be 'observe' or 'interact'")
        placement_raw = (placement or "auto").strip().lower()
        if placement_raw not in {"auto", "keep", "virtual"}:
            raise ValueError("placement must be 'auto', 'keep' or 'virtual'")
        vdd_mode = str(self.settings.vdd_mode or "off").lower()
        if placement_raw == "virtual" and vdd_mode == "off":
            raise WMISError(
                VDD_UNAVAILABLE,
                "Virtual display mode is disabled.",
                hint="Set WMIS_VDD_MODE=prefer (or require) and install/configure the virtual display driver first.",
            )
        resolved_placement = "keep"
        fallback_reason = ""
        display: dict[str, Any] | None = None
        monitor_index = 0
        if placement_raw == "virtual":
            resolved_placement = "virtual"
        elif placement_raw == "auto" and vdd_mode in {"prefer", "require"}:
            resolved_placement = "virtual"
        if resolved_placement == "virtual":
            probe = probe_virtual_display(self.settings)
            if not probe.get("available"):
                if vdd_mode == "require" or placement_raw == "virtual":
                    raise WMISError(
                        VDD_UNAVAILABLE,
                        f"No safe virtual display is available ({probe.get('reason') or 'unavailable'}).",
                        details=probe,
                        hint="Install the signed Virtual-Display-Driver (MttVDD), configure one non-primary extended virtual monitor, and keep it non-overlapping with physical displays.",
                    )
                resolved_placement = "keep"
                fallback_reason = f"vdd_unavailable:{probe.get('reason') or 'unavailable'}"
            else:
                from windows_mcp_isolated.runtime.wgc_capture import wgc_available

                if not wgc_available():
                    if vdd_mode == "require" or placement_raw == "virtual":
                        raise WMISError(
                            VDD_UNAVAILABLE,
                            "Windows Graphics Capture (windows-capture) is unavailable.",
                            details={"reason": "wgc_unavailable", "probe": probe},
                            hint="Install the windows-capture dependency (uv sync), or use WMIS_VDD_MODE=off / placement='keep' for Route 2 (shared desktop PrintWindow).",
                        )
                    resolved_placement = "keep"
                    fallback_reason = "wgc_unavailable"
                else:
                    display = probe.get("selected")
                    try:
                        monitor_index = monitor_index_for_display(display)
                    except Exception as exc:  # noqa: BLE001
                        if vdd_mode == "require" or placement_raw == "virtual":
                            raise WMISError(
                                VDD_UNAVAILABLE,
                                f"Could not map the virtual display to a WGC monitor index: {exc}",
                                details={"reason": "monitor_mapping_failed", "probe": probe},
                            ) from exc
                        resolved_placement = "keep"
                        fallback_reason = f"monitor_mapping_failed:{exc}"
        route = ROUTE_SHARED_VDD if resolved_placement == "virtual" else ROUTE_SHARED_DESKTOP
        will_move_window = resolved_placement == "virtual"
        share_mode = "virtual-display" if will_move_window else "window"
        route_limitations = _limitations_for(route)
        cand = self._candidate(window_id)
        # A full-display share owns the whole virtual monitor; another approved window
        # joins that existing session instead of opening a second capture of the screen.
        join_share_id = ""
        if will_move_window and display:
            with self._lock:
                for existing in self._sessions.values():
                    if (
                        existing.is_full_display()
                        and existing.vdd_display
                        and str(existing.vdd_display.get("device", "")) == str(display.get("device", ""))
                        and existing.hwnd != cand["hwnd"]
                    ):
                        join_share_id = existing.share_id
                        break
        countdown = max(0.0, float(self.settings.shared_consent_countdown_seconds))
        with self._lock:
            for session in self._sessions.values():
                if session.hwnd == cand["hwnd"] and session.scope == scope:
                    return {"status": "already_shared", "session": session.public()}
            self._request_counter += 1
            now_mono = time.monotonic()
            now_wall = time.time()
            request = {
                "id": self._request_counter,
                "window_id": window_id,
                "hwnd": cand["hwnd"],
                "pid": cand["pid"],
                "exe": cand["exe"],
                "title": cand["title"],
                "class_name": cand["class_name"],
                "scope": scope,
                "placement": resolved_placement,
                "route": route,
                "share_mode": share_mode,
                "display_device": str((display or {}).get("device", "")),
                "display_rect": dict((display or {}).get("rect") or {}),
                "monitor_index": int(monitor_index),
                "join_share_id": join_share_id,
                "will_move_window": will_move_window,
                "will_share_full_display": will_move_window,
                "limitations": route_limitations,
                "fallback_reason": fallback_reason,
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
                    "Waiting for the user to approve in the monitor window; if nobody answers, "
                    "the share is approved automatically after the countdown. AI cannot approve its own request."
                    + (
                        " Route 3 shares the whole virtual display (full-screen capture, including same-app popups/menus/dialogs) and temporarily moves the approved window (and later same-app windows) there; everything is restored on release/revoke."
                        if will_move_window
                        else ""
                    )
                ),
            }

    def pending_request(self) -> dict[str, Any] | None:
        with self._lock:
            pending = self._pending
            if pending is None:
                return None
            if time.monotonic() >= float(pending["expires_mono"]):
                self._pending = None
                self._cancel_pending_timer_locked()
                already_approving = any(
                    int(a.get("request_id", -1)) == int(pending["id"]) and a.get("state") == "approving"
                    for a in self._approvals_active.values()
                )
                if not already_approving:
                    # Countdown expiry starts the same asynchronous approval path and
                    # records source="auto_countdown"; it never blocks status() callers.
                    self._start_approval_locked(pending, source="auto_countdown")
                return None
            return self._public_pending_locked(pending)

    def _on_pending_timer(self, request_id: int) -> None:
        pending: dict[str, Any] | None = None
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
            pending = request
            if pending is not None:
                already_approving = any(
                    int(a.get("request_id", -1)) == int(pending["id"]) and a.get("state") == "approving"
                    for a in self._approvals_active.values()
                )
                if not already_approving:
                    self._start_approval_locked(pending, source="auto_countdown")
                pending = None

    # ------------------------------------------------------------------
    # Asynchronous approval jobs + audit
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
        approval_id = f"a{self._approval_counter}"
        now = time.time()
        approval: dict[str, Any] = {
            "approval_id": approval_id,
            "request_id": int(pending.get("id") or 0),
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
            "share_id": "",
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
            name=f"wmis-share-approve-{approval_id}",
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
            result = self._grant_request(pending, approval=approval)
            approval["state"] = "approved"
            approval["stage"] = "done"
            session_public = result.get("session") if isinstance(result, dict) else None
            if isinstance(session_public, dict):
                approval["share_id"] = str(session_public.get("share_id") or "")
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
            with self._lock:
                if len(self._approval_threads) > 32:
                    self._approval_threads = [t for t in self._approval_threads if t.is_alive()][-16:]
            ok = error is None
            logger.info(
                "Share:approve approval_id=%s request_id=%s source=%s ok=%s duration_ms=%.1f stages=%s%s",
                approval.get("approval_id"),
                approval.get("request_id"),
                approval.get("source"),
                ok,
                float(approval.get("duration_ms") or 0.0),
                approval.get("stages") or {},
                "" if ok else f" error={approval.get('error')}",
            )
            self._emit_event(
                "approval",
                {
                    "manager": "shared",
                    "ok": ok,
                    "approval_id": approval.get("approval_id"),
                    "request_id": approval.get("request_id"),
                    "source": approval.get("source"),
                    "duration_ms": approval.get("duration_ms"),
                    "stages": dict(approval.get("stages") or {}),
                    "share_id": approval.get("share_id") or "",
                    "error": approval.get("error") or "",
                    "code": approval.get("code") or "",
                    "result_summary": (
                        f"share {approval.get('share_id')} approved by {approval.get('source')} "
                        f"in {approval.get('duration_ms')} ms"
                        if ok
                        else f"approval failed ({approval.get('code')}): {approval.get('error')}"
                    ),
                },
            )
            if approval.get("source") == "auto_countdown":
                self._emit_auto_approve(pending, result, error)
            self._emit_event("state", {"reason": "approval"})

    # ------------------------------------------------------------------
    # Virtual display placement / WGC session helpers
    # ------------------------------------------------------------------
    def _start_wgc(self, session: SharedSession) -> None:
        """Legacy window-level WGC session (fallback when monitor capture is unavailable)."""
        if session.wgc_session is not None:
            session.capture_backend = "wgc"
            return
        try:
            from windows_mcp_isolated.runtime.wgc_capture import WgcSession

            fps = max(1.0, float(self.settings.preview_fps))
            interval_ms = max(33, int(round(1000.0 / fps)))
            wgc = WgcSession(
                int(session.hwnd),
                minimum_update_interval_ms=interval_ms,
                cursor_capture=False,
                draw_border=False,
            )
            wgc.wait_for_frame(0.6)
            session.wgc_session = wgc
            session.capture_backend = "wgc" if wgc.latest_frame() is not None and not wgc.closed else "printwindow"
        except Exception as exc:  # noqa: BLE001
            session.wgc_session = None
            session.capture_backend = "printwindow"
            self._emit_event(
                "vdd_wgc_failed",
                {"share_id": session.share_id, "hwnd": session.hwnd, "error": str(exc), "result_summary": "WGC unavailable; falling back to PrintWindow"},
            )

    def _start_monitor_wgc(self, session: SharedSession) -> bool:
        """Start whole-virtual-display WGC capture; validate frame size against the display rect."""
        try:
            from windows_mcp_isolated.runtime.wgc_capture import WgcMonitorSession

            display = session.vdd_display or {}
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
            session.share_mode = "virtual-display"
            return True
        except Exception as exc:  # noqa: BLE001
            session.wgc_session = None
            session.capture_backend = "printwindow"
            self._emit_event(
                "vdd_monitor_wgc_failed",
                {
                    "share_id": session.share_id,
                    "hwnd": session.hwnd,
                    "error": str(exc),
                    "result_summary": "WGC monitor capture unavailable; trying window-level fallback",
                },
            )
            return False

    def _close_wgc(self, session: SharedSession) -> None:
        wgc = session.wgc_session
        session.wgc_session = None
        if wgc is not None:
            try:
                wgc.close()
            except Exception:
                pass

    def _journal_entry_for_session(self, session: SharedSession, *, phase: str = "placed") -> dict[str, Any]:
        entry: dict[str, Any] = {
            "share_id": session.share_id,
            "display": session.vdd_display or {},
            "topology_before": list(session.vdd_topology_before or []),
            "phase": phase,
            "moved_at": time.time(),
            "windows": [dict(record) for record in session.moved_windows],
        }
        if not entry["windows"] and session.original_placement:
            # Legacy single-window shape kept for compatibility.
            entry.update(
                {
                    "hwnd": int(session.hwnd),
                    "pid": int(session.pid),
                    "class_name": session.class_name,
                    "saved": session.original_placement,
                }
            )
        return entry

    def _sync_session_journal(self, session: SharedSession, *, phase: str = "placed") -> None:
        if not session.moved_windows and not session.original_placement:
            return
        self._journal().upsert(self._journal_entry_for_session(session, phase=phase))

    def _apply_virtual_placement(self, session: SharedSession, *, stages: dict[str, float] | None = None) -> None:
        hwnd = int(session.hwnd)
        t0 = time.perf_counter()
        probe = probe_virtual_display(self.settings)
        _add_stage(stages, "probe_display", (time.perf_counter() - t0) * 1000)
        display = probe.get("selected")
        if not display or not display.get("safe"):
            raise WMISError(
                VDD_UNAVAILABLE,
                f"No safe virtual display is available ({probe.get('reason') or 'unavailable'}).",
                details=probe,
                hint="Install the signed Virtual-Display-Driver (MttVDD), configure one non-primary extended virtual monitor, and keep it non-overlapping with physical displays.",
            )
        if api.is_iconic(hwnd):
            raise WMISError(WINDOW_NOT_RENDERABLE, "The shared window is minimized and cannot be moved to a virtual display.")
        if api.is_window_cloaked(hwnd):
            raise WMISError(
                VDD_UNAVAILABLE,
                "The shared window is on another Windows virtual desktop (cloaked); move it to the current desktop before using the virtual-display mode.",
                details={"reason": "window_cloaked_other_virtual_desktop", "display": display},
            )
        t0 = time.perf_counter()
        topology_before = snapshot_topology(self.settings)
        _add_stage(stages, "topology", (time.perf_counter() - t0) * 1000)
        try:
            t0 = time.perf_counter()
            saved = save_window_state(hwnd)
        except Exception as exc:  # noqa: BLE001
            raise WMISError(VDD_UNAVAILABLE, f"Could not read the window placement: {exc}") from exc
        _add_stage(stages, "save_state", (time.perf_counter() - t0) * 1000)
        journal = self._journal()
        record = {
            "hwnd": hwnd,
            "pid": int(session.pid),
            "class_name": session.class_name,
            "title": session.title,
            "saved": saved,
            "phase": "moving",
            "moved_at": time.time(),
        }
        entry = {
            "share_id": session.share_id,
            "display": display,
            "topology_before": topology_before,
            "phase": "moving",
            "moved_at": time.time(),
            "windows": [dict(record)],
        }
        t0 = time.perf_counter()
        journal.upsert(entry)
        _add_stage(stages, "journal", (time.perf_counter() - t0) * 1000)
        try:
            t0 = time.perf_counter()
            moved = move_window_to_display(hwnd, display)
            _add_stage(stages, "move_window", (time.perf_counter() - t0) * 1000)
        except WindowMoveError as exc:
            journal.remove(session.share_id)
            raise WMISError(
                VDD_UNAVAILABLE,
                str(exc),
                details={"reason": exc.reason, "result": exc.result},
                hint="The shared window was not moved; its original placement is kept.",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            restore_window(hwnd, saved)
            journal.remove(session.share_id)
            raise WMISError(VDD_UNAVAILABLE, f"Failed to move the shared window to the virtual display: {exc}") from exc
        saved_final = moved.get("saved") or saved
        session.placement = "virtual"
        session.share_mode = "virtual-display"
        session.original_placement = saved_final
        session.vdd_display = display
        session.vdd_topology_before = topology_before
        session.vdd_monitor_index = 0
        session.allowed_pids = {int(session.pid)}
        session.root_windows = {hwnd}
        session.moved_windows = [{**record, "saved": saved_final, "phase": "placed", "placed_rect": _rect_dict(hwnd)}]
        session.rect = _rect_dict(hwnd)
        session.top_windows = _same_pid_top_windows(session.pid)
        # Same-pid windows that already existed on the physical desktop before approval
        # are not "popups opened by the shared app" and are left untouched.
        display_rect = self._display_rect_tuple(session)
        baseline: set[int] = set()
        t0 = time.perf_counter()
        if display_rect is not None:
            for other in api.enum_windows():
                try:
                    if other == hwnd or not api.is_window(other) or not api.is_window_visible(other):
                        continue
                    if api.get_window_pid(other) != session.pid:
                        continue
                    rect = api.get_window_rect(other)
                    if rect.width() < 60 or rect.height() < 40:
                        continue
                    if not self._window_intersects_display(rect, display_rect):
                        baseline.add(int(other))
                except Exception:
                    continue
        _add_stage(stages, "adopt_windows", (time.perf_counter() - t0) * 1000)
        session.baseline_pid_windows = baseline
        entry.update({"phase": "placed", "windows": [dict(session.moved_windows[0])]})
        t0 = time.perf_counter()
        journal.upsert(entry)
        _add_stage(stages, "journal", (time.perf_counter() - t0) * 1000)
        t0 = time.perf_counter()
        started = self._start_monitor_wgc(session)
        _add_stage(stages, "start_capture", (time.perf_counter() - t0) * 1000)
        if not started:
            # Monitor capture unavailable: fall back to the existing window-level WGC,
            # then to Route 2 PrintWindow if that also fails.
            session.share_mode = "window"
            session.allowed_pids = set()
            session.root_windows = set()
            t0 = time.perf_counter()
            self._start_wgc(session)
            _add_stage(stages, "start_capture", (time.perf_counter() - t0) * 1000)
            if session.wgc_session is None or session.capture_backend != "wgc":
                self._fallback_from_virtual(session, "wgc_monitor_unavailable")

    def _join_full_display_session(self, session: SharedSession, pending: dict[str, Any]) -> None:
        """Move another approved window onto the already-shared virtual display."""
        hwnd = int(pending["hwnd"])
        pid = int(pending["pid"])
        display = session.vdd_display or {}
        if api.is_iconic(hwnd):
            raise WMISError(WINDOW_NOT_RENDERABLE, "The window is minimized and cannot be moved to the shared virtual display.")
        if api.is_window_cloaked(hwnd):
            raise WMISError(
                VDD_UNAVAILABLE,
                "The window is on another Windows virtual desktop (cloaked) and cannot join the shared virtual display.",
                details={"reason": "window_cloaked_other_virtual_desktop"},
            )
        try:
            saved = save_window_state(hwnd)
        except Exception as exc:  # noqa: BLE001
            raise WMISError(VDD_UNAVAILABLE, f"Could not read the window placement: {exc}") from exc
        record = {
            "hwnd": hwnd,
            "pid": pid,
            "class_name": str(pending.get("class_name") or ""),
            "title": str(pending.get("title") or ""),
            "saved": saved,
            "phase": "moving",
            "moved_at": time.time(),
        }
        with self._lock:
            session.moved_windows.append(record)
            self._sync_session_journal(session, phase="placed")

        def _drop_record() -> None:
            with self._lock:
                session.moved_windows = [item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) != hwnd]
                self._sync_session_journal(session, phase="placed")

        try:
            moved = move_window_to_display(hwnd, display)
        except WindowMoveError as exc:
            _drop_record()
            raise WMISError(
                VDD_UNAVAILABLE,
                str(exc),
                details={"reason": exc.reason, "result": exc.result},
                hint="The additional window was not moved; the existing share is unchanged.",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            restore_window(hwnd, saved)
            _drop_record()
            raise WMISError(VDD_UNAVAILABLE, f"Failed to move the window to the shared virtual display: {exc}") from exc
        saved_final = moved.get("saved") or saved
        with self._lock:
            for item in session.moved_windows:
                if int(item.get("hwnd", 0) or 0) == hwnd:
                    item.update({"saved": saved_final, "phase": "placed", "placed_rect": _rect_dict(hwnd)})
            session.allowed_pids.add(pid)
            session.root_windows.add(hwnd)
            if str(pending.get("scope") or "") == "interact":
                session.scope = "interact"
            session.labels.clear()
            session.state = "active"
            session.state_reason = ""
            self._sync_session_journal(session, phase="placed")

    def _fallback_from_virtual(self, session: SharedSession, reason: str) -> None:
        """WGC failed after the move: restore the windows and fall back to Route 2."""
        restored = self._restore_session_window(session)
        if restored.get("restored"):
            session.fallback_reason = reason
            session.vdd_display = None
            session.original_placement = None
            session.moved_windows = []
            session.share_mode = "window"
            session.allowed_pids = set()
            session.root_windows = set()
            session.vdd_monitor_index = 0
            session.capture_backend = "printwindow"
        else:
            session.fallback_reason = f"{reason};restore_failed:{restored.get('reason') or 'restore_failed'}"
        self._emit_event(
            "vdd_fallback",
            {
                "share_id": session.share_id,
                "hwnd": session.hwnd,
                "reason": session.fallback_reason,
                "restored": bool(restored.get("restored")),
                "result_summary": "Route 3 unavailable; falling back to Route 2 (shared desktop)",
            },
        )

    def _restore_session_window(self, session: SharedSession) -> dict[str, Any]:
        self._close_wgc(session)
        if session.placement != "virtual":
            return {"restored": True, "reason": "not_moved", "expected": False}
        if session.moved_windows:
            records = [dict(item) for item in session.moved_windows]
        elif session.original_placement:
            records = [
                {
                    "hwnd": int(session.hwnd),
                    "pid": int(session.pid),
                    "class_name": session.class_name,
                    "saved": session.original_placement,
                    "phase": "placed",
                }
            ]
        else:
            session.vdd_restore_status = "failed:placement_missing"
            return {"restored": False, "reason": "placement_missing", "expected": True}
        if any(not record.get("saved") for record in records):
            session.vdd_restore_status = "failed:placement_missing"
            return {"restored": False, "reason": "placement_missing", "expected": True}
        results = restore_window_records(records, restore_fn=restore_window)
        restored = all(bool(item.get("restored")) for item in results)
        first_failure = next((item for item in results if not item.get("restored")), None)
        reason = str(first_failure.get("reason", "restore_failed")) if first_failure else ""
        session.vdd_restore_status = "restored" if restored else f"failed:{reason or 'restore_failed'}"
        journal = self._journal()
        if restored:
            journal.remove(session.share_id)
            session.placement = "physical"
            session.original_placement = None
            session.allowed_pids = set()
            session.root_windows = set()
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

    def _grant_request(self, pending: dict[str, Any], *, approval: dict[str, Any] | None = None) -> dict[str, Any]:
        hwnd = int(pending["hwnd"])
        if not api.is_window(hwnd):
            raise WMISError(WINDOW_LOST, "The requested window no longer exists.")
        stages: dict[str, float] | None = approval.get("stages") if isinstance(approval, dict) else None
        source = str((approval or {}).get("source") or "")
        if isinstance(approval, dict) and stages is not None:
            approval["stage"] = "connecting"
        # Serialize approval/migration with captures and input, and only publish a new
        # session after placement/WGC setup has settled (so status never observes a
        # half-migrated Route 3 session).
        placement = str(pending.get("placement") or "keep")
        requested_fallback = str(pending.get("fallback_reason") or "")
        with self._op_lock:
            with self._lock:
                # Upgrade an existing session on the same window instead of duplicating it.
                session = next((s for s in self._sessions.values() if s.hwnd == hwnd), None)
                if session is not None:
                    if pending["scope"] == "interact":
                        session.scope = "interact"
                    session.state = "active"
                    session.state_reason = ""
                    session.approved_by = source
                    if requested_fallback and not session.fallback_reason:
                        session.fallback_reason = requested_fallback
                    if session.placement != "virtual":
                        session.rect = _rect_dict(hwnd)
                        session.top_windows = _same_pid_top_windows(session.pid)
            if session is not None:
                if isinstance(approval, dict):
                    approval["stage"] = "granting"
                if placement == "virtual" and session.placement != "virtual":
                    self._apply_virtual_placement(session, stages=stages)
                elif session.placement == "virtual" and session.wgc_session is None:
                    t0 = time.perf_counter()
                    if session.share_mode == "virtual-display" and session.vdd_display:
                        if not self._start_monitor_wgc(session):
                            session.share_mode = "window"
                            self._start_wgc(session)
                    else:
                        self._start_wgc(session)
                    _add_stage(stages, "start_capture", (time.perf_counter() - t0) * 1000)
                    if session.wgc_session is None or session.capture_backend not in {"wgc", "wgc-monitor"}:
                        self._fallback_from_virtual(session, "wgc_unavailable")
                with self._lock:
                    session.state = "active"
                    session.state_reason = ""
                    if session.placement != "virtual":
                        session.rect = _rect_dict(hwnd)
                        session.top_windows = _same_pid_top_windows(session.pid)
                    public = session.public()
                return {"status": "approved", "session": public}

            if placement == "virtual":
                t0 = time.perf_counter()
                probe = probe_virtual_display(self.settings)
                _add_stage(stages, "probe_display", (time.perf_counter() - t0) * 1000)
                display = probe.get("selected") or {}
                device = str(display.get("device", ""))
                with self._lock:
                    existing_full = next(
                        (
                            s
                            for s in self._sessions.values()
                            if s.is_full_display() and str((s.vdd_display or {}).get("device", "")) == device
                        ),
                        None,
                    )
                if existing_full is not None:
                    if requested_fallback and not existing_full.fallback_reason:
                        existing_full.fallback_reason = requested_fallback
                    existing_full.approved_by = source
                    self._join_full_display_session(existing_full, pending)
                    with self._lock:
                        existing_full.state = "active"
                        existing_full.state_reason = ""
                        public = existing_full.public()
                    return {"status": "approved", "session": public, "joined_share_id": existing_full.share_id}

            if isinstance(approval, dict):
                approval["stage"] = "creating_session"
            t0 = time.perf_counter()
            with self._lock:
                self._share_counter += 1
                share_id = f"s{self._share_counter}"
                session = SharedSession(
                    share_id=share_id,
                    window_id=str(pending["window_id"]),
                    hwnd=hwnd,
                    pid=int(pending["pid"]),
                    exe=str(pending["exe"]),
                    class_name=str(pending["class_name"]),
                    title=str(pending["title"]),
                    scope=str(pending["scope"]),
                    rect=_rect_dict(hwnd),
                    top_windows=_same_pid_top_windows(int(pending["pid"])),
                    approved_by=source,
                )
                created_new = True
            _add_stage(stages, "create_session", (time.perf_counter() - t0) * 1000)
            if requested_fallback and not session.fallback_reason:
                session.fallback_reason = requested_fallback
            if placement == "virtual":
                self._apply_virtual_placement(session, stages=stages)
            with self._lock:
                session.state = "active"
                session.state_reason = ""
                if session.placement != "virtual":
                    session.rect = _rect_dict(hwnd)
                    session.top_windows = _same_pid_top_windows(session.pid)
                if created_new:
                    self._sessions[session.share_id] = session
                public = session.public()
            return {"status": "approved", "session": public}

    def _emit_auto_approve(
        self,
        pending: dict[str, Any],
        result: dict[str, Any] | None,
        error: Exception | None,
    ) -> None:
        if error is not None or not isinstance(result, dict):
            self._emit_event(
                "auto_approve",
                {
                    "ok": False,
                    "request_id": pending.get("id"),
                    "window_id": pending.get("window_id"),
                    "scope": pending.get("scope"),
                    "error": str(error) if error is not None else "approval failed",
                    "code": getattr(error, "code", "ERROR"),
                    "result_summary": f"auto approval failed: {error}",
                },
            )
            return
        session = result.get("session") or {}
        self._emit_event(
            "auto_approve",
            {
                "ok": True,
                "request_id": pending.get("id"),
                "window_id": pending.get("window_id"),
                "scope": session.get("scope"),
                "share_id": session.get("share_id"),
                "result_summary": f"share {session.get('share_id')} granted after consent countdown",
            },
        )

    def approve_share(self, request_id: int | None = None, *, source: str = "user_api") -> dict[str, Any]:
        """User-only: acknowledge immediately, finish migration/WGC in the background.

        Returns ``{"status": "approving", ...}`` right away (the HTTP call must not wait
        for window migration/WGC setup); the monitor UI follows ``shared.approval`` via
        the WebSocket state stream until it becomes ``approved`` or ``failed``.
        """
        source = str(source or "user_api")
        if source not in {"user_click", "user_api"}:
            source = "user_api"
        with self._lock:
            pending = self._pending
            if pending is None:
                # Race: a countdown (or a double click) already moved this request into
                # the asynchronous approval job; return that job instead of an error.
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
                raise WMISError(SHARE_REQUEST_NOT_FOUND, "No pending share request to approve.")
            if request_id is not None and int(request_id) != int(pending["id"]):
                raise WMISError(SHARE_REQUEST_NOT_FOUND, f"Pending share request id {request_id!r} does not match.")
            self._pending = None
            self._cancel_pending_timer_locked()
            approval = self._start_approval_locked(pending, source=source)
            return {
                "status": "approving",
                "approval_id": approval["approval_id"],
                "approval": self._public_approval_locked(approval),
                "source": source,
            }

    def deny_share(self, request_id: int | None = None) -> dict[str, Any]:
        with self._lock:
            pending = self._pending
            if pending is None:
                raise WMISError(SHARE_REQUEST_NOT_FOUND, "No pending share request to deny.")
            if request_id is not None and int(request_id) != int(pending["id"]):
                raise WMISError(SHARE_REQUEST_NOT_FOUND, f"Pending share request id {request_id!r} does not match.")
            self._pending = None
            self._cancel_pending_timer_locked()
        return {"status": "denied"}

    def release_share(self, share_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.pop(str(share_id), None)
        if session is None:
            raise WMISError(WINDOW_NOT_SHARED, f"No active share session {share_id!r}.")
        restored = self._restore_session_window(session)
        return {
            "status": "released",
            "share_id": session.share_id,
            "restored": restored.get("restored"),
            "restore_status": session.vdd_restore_status,
            "restore_reason": restored.get("reason", ""),
        }

    def revoke_share(self, share_id: str | None = None) -> dict[str, Any]:
        """User-initiated recall (monitor / local control API): ends one or all shares."""
        with self._lock:
            if share_id:
                session = self._sessions.pop(str(share_id), None)
                if session is None:
                    raise WMISError(WINDOW_NOT_SHARED, f"No active share session {share_id!r}.")
                sessions = [session]
            else:
                sessions = list(self._sessions.values())
                self._sessions.clear()
        results = []
        for session in sessions:
            restored = self._restore_session_window(session)
            results.append(
                {
                    "share_id": session.share_id,
                    "restored": restored.get("restored"),
                    "restore_status": session.vdd_restore_status,
                    "restore_reason": restored.get("reason", ""),
                }
            )
        if share_id:
            return {"status": "revoked", "share_id": sessions[0].share_id, **results[0]}
        return {"status": "revoked", "share_ids": [s.share_id for s in sessions], "restores": results}

    def resume_share(self, share_id: str | None = None) -> dict[str, Any]:
        """User asks AI to continue; live user-priority reasons still win."""
        with self._lock:
            sessions = [s for s in self._sessions.values() if not share_id or s.share_id == share_id]
        if not sessions:
            raise WMISError(WINDOW_NOT_SHARED, f"No active share session {share_id!r}.")
        out = []
        for session in sessions:
            reasons = self._evaluate(session)
            out.append({"share_id": session.share_id, "state": session.state, "state_reason": session.state_reason, "reasons": reasons})
        return {"status": "checked", "sessions": out}

    def release_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._pending = None
            self._cancel_pending_timer_locked()
        for session in sessions:
            try:
                self._restore_session_window(session)
            except Exception:
                continue

    def active_sessions(self) -> list[SharedSession]:
        with self._lock:
            return list(self._sessions.values())

    def _update_pointer(
        self,
        session: SharedSession,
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
            pointer["source"] = "shared"
            pointer["seq"] = int(pointer.get("seq") or 0) + 1
            if press:
                pointer["press_seq"] = int(pointer.get("press_seq") or 0) + 1
                pointer["press_ts"] = time.time()

    def _pointer_copy(self, session: SharedSession) -> dict[str, Any]:
        with self._lock:
            return dict(session.pointer)

    # ------------------------------------------------------------------
    # Status / yield arbitration
    # ------------------------------------------------------------------
    def _get_session(self, share_id: str) -> SharedSession:
        with self._lock:
            session = self._sessions.get(str(share_id))
        if session is None:
            raise WMISError(WINDOW_NOT_SHARED, f"No active share session {share_id!r}.", hint="Call ShareWindow(action='list') and ask the user to approve a window first.")
        return session

    def _resolve_hwnd(self, session: SharedSession) -> int | None:
        hwnd = session.hwnd
        if api.is_window(hwnd) and api.get_window_pid(hwnd) == session.pid and api.get_class_name(hwnd) == session.class_name:
            return hwnd
        # Window may have been destroyed and recreated by the same process (e.g. close to
        # tray, then reopen). Rebind only when there is exactly one same-class window.
        candidates: list[int] = []
        for h in api.enum_windows():
            if not api.is_window(h):
                continue
            try:
                if api.get_window_pid(h) == session.pid and api.get_class_name(h) == session.class_name:
                    candidates.append(h)
            except Exception:
                continue
        if len(candidates) == 1:
            session.hwnd = int(candidates[0])
            session.title = api.get_window_text(session.hwnd) or session.title
            session.labels.clear()
            session.rect = None
            session.top_windows = _same_pid_top_windows(session.pid)
            return session.hwnd
        return None

    @staticmethod
    def _display_rect_tuple(session: SharedSession) -> tuple[int, int, int, int] | None:
        rect = (session.vdd_display or {}).get("rect") or {}
        if not rect:
            return None
        return (int(rect.get("left", 0)), int(rect.get("top", 0)), int(rect.get("right", 0)), int(rect.get("bottom", 0)))

    @staticmethod
    def _window_intersects_display(rect: Any, display_rect: tuple[int, int, int, int]) -> bool:
        """True when the window actually lives on the display (center inside its bounds).

        A naive rect intersection would treat a primary-screen window that slightly
        spills over the shared display's left edge (DWM invisible borders / DPI scaling)
        as if it were on the virtual display.
        """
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

    def _is_window_allowed(self, session: SharedSession, hwnd: int) -> bool:
        """Approved PIDs, their same-PID windows and owner/owned chains (menus/popups/dialogs)."""
        pids = session.allowed_pids or {int(session.pid)}
        try:
            if int(api.get_window_pid(hwnd)) in pids:
                return True
        except Exception:
            return False
        try:
            owner = int(api.get_window_owner(hwnd) or 0)
            seen: set[int] = set()
            for _ in range(8):
                if not owner or owner in seen:
                    break
                seen.add(owner)
                root = int(api.get_ancestor(owner, api.GA_ROOT) or owner)
                if root != owner:
                    seen.add(root)
                for candidate in (owner, root):
                    try:
                        if int(api.get_window_pid(candidate)) in pids:
                            return True
                    except Exception:
                        continue
                owner = int(api.get_window_owner(root) or 0)
        except Exception:
            pass
        return False

    def _allowed_display_windows(self, session: SharedSession) -> list[dict[str, Any]]:
        """Allowed visible top-level windows on the shared virtual display, in z-order (top first)."""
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
                if not self._is_window_allowed(session, hwnd):
                    continue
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

    def _foreign_display_windows(self, session: SharedSession) -> list[int]:
        """Visible windows of other processes sitting on the shared virtual display."""
        display_rect = self._display_rect_tuple(session)
        if display_rect is None:
            return []
        try:
            own_pid = int(api.kernel32.GetCurrentProcessId())
        except Exception:
            own_pid = 0
        foreign: list[int] = []
        for hwnd in api.enum_windows():
            try:
                if not api.is_window(hwnd) or not api.is_window_visible(hwnd):
                    continue
                if api.is_iconic(hwnd) or api.is_window_cloaked(hwnd):
                    continue
                cls = api.get_class_name(hwnd)
                if cls in SHELL_WINDOW_CLASSES:
                    continue
                pid = int(api.get_window_pid(hwnd))
                if pid == own_pid:
                    continue
                rect = api.get_window_rect(hwnd)
                if not self._window_intersects_display(rect, display_rect):
                    continue
                if self._is_window_allowed(session, hwnd):
                    continue
                foreign.append(int(hwnd))
            except Exception:
                continue
        return foreign

    def _untracked_pid_windows_outside_display(self, session: SharedSession) -> list[int]:
        display_rect = self._display_rect_tuple(session)
        if display_rect is None:
            return []
        pids = session.allowed_pids or {int(session.pid)}
        outside: list[int] = []
        for hwnd in api.enum_windows():
            try:
                if not api.is_window(hwnd) or not api.is_window_visible(hwnd):
                    continue
                if api.is_iconic(hwnd) or api.is_window_cloaked(hwnd):
                    continue
                if int(api.get_window_pid(hwnd)) not in pids:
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
                outside.append(int(hwnd))
            except Exception:
                continue
        return outside

    def _adopt_new_pid_windows(self, session: SharedSession) -> list[int]:
        """Move newly opened same-app windows found on a physical display to the shared VDD.

        Same-PID popups already created on the shared virtual display are simply part of
        the full-screen capture and allowed set, so they no longer trigger a yield.
        """
        if not session.is_full_display():
            return []
        display = session.vdd_display or {}
        display_rect = self._display_rect_tuple(session)
        if display_rect is None or not display.get("safe"):
            return []
        pids = session.allowed_pids or {int(session.pid)}
        failed: list[int] = []
        for hwnd in list(api.enum_windows()):
            try:
                if not api.is_window(hwnd) or not api.is_window_visible(hwnd):
                    continue
                if api.is_iconic(hwnd) or api.is_window_cloaked(hwnd):
                    continue
                if int(api.get_window_pid(hwnd)) not in pids:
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
                    continue
                if int(hwnd) in session.baseline_pid_windows:
                    continue
                if int(hwnd) in session.root_windows or int(hwnd) in session.adopt_failed:
                    continue
                if any(int(item.get("hwnd", 0) or 0) == int(hwnd) for item in session.moved_windows):
                    continue
                try:
                    saved = save_window_state(int(hwnd))
                    record = {
                        "hwnd": int(hwnd),
                        "pid": int(api.get_window_pid(hwnd)),
                        "class_name": cls,
                        "title": api.get_window_text(hwnd),
                        "saved": saved,
                        "phase": "moving",
                        "moved_at": time.time(),
                        "auto_adopted": True,
                    }
                    with self._lock:
                        session.moved_windows.append(record)
                        self._sync_session_journal(session, phase="placed")
                    try:
                        moved = move_window_to_display(int(hwnd), display)
                    except Exception:
                        with self._lock:
                            session.moved_windows = [item for item in session.moved_windows if int(item.get("hwnd", 0) or 0) != int(hwnd)]
                            session.adopt_failed.add(int(hwnd))
                            self._sync_session_journal(session, phase="placed")
                        restore_window(int(hwnd), saved)
                        failed.append(int(hwnd))
                        continue
                    saved_final = moved.get("saved") or saved
                    with self._lock:
                        for item in session.moved_windows:
                            if int(item.get("hwnd", 0) or 0) == int(hwnd):
                                item.update({"saved": saved_final, "phase": "placed", "placed_rect": _rect_dict(int(hwnd))})
                        session.root_windows.add(int(hwnd))
                        self._sync_session_journal(session, phase="placed")
                except Exception:
                    with self._lock:
                        session.adopt_failed.add(int(hwnd))
                    failed.append(int(hwnd))
            except Exception:
                continue
        return failed

    def _yield_reasons(self, session: SharedSession) -> list[str]:
        reasons: list[str] = []
        hwnd = self._resolve_hwnd(session)
        if hwnd is None:
            return ["window_lost"]
        if not api.is_window_visible(hwnd) or api.is_iconic(hwnd):
            reasons.append("window_hidden")
        if session.is_full_display():
            # Route 3 full-display sharing: the virtual display is separate from the user's
            # physical screens, so physical input/foreground on the primary desktop does
            # not yield. Same-app popups on the virtual display are part of the share.
            if session.rect is not None:
                try:
                    live = _rect_dict(hwnd)
                    if live != session.rect:
                        reasons.append("geometry_changed")
                except Exception:
                    pass
            try:
                foreign = self._foreign_display_windows(session)
                if foreign:
                    reasons.append("foreign_window_on_display")
            except Exception:
                pass
            try:
                outside = self._untracked_pid_windows_outside_display(session)
                if outside:
                    reasons.append("app_window_opened")
            except Exception:
                pass
            return reasons
        fg = api.get_foreground_window()
        if fg:
            try:
                fg_root = api.get_ancestor(fg, api.GA_ROOT) or fg
                if fg_root == hwnd or api.get_window_pid(fg) == session.pid:
                    reasons.append("target_foreground")
            except Exception:
                pass
        age = api.get_last_input_age_ms()
        # A window placed on its own virtual display is not on the user's physical
        # screens, so the user's physical keyboard/mouse activity does not touch it;
        # explicit Take Back / revoke still ends the share immediately.
        if session.placement != "virtual" and age is not None and age < self.settings.shared_yield_idle_ms:
            reasons.append("user_input_recent")
        if session.rect is not None:
            try:
                live = _rect_dict(hwnd)
                if live != session.rect:
                    reasons.append("geometry_changed")
            except Exception:
                pass
        try:
            new_windows = _same_pid_top_windows(session.pid) - session.top_windows
            if new_windows:
                reasons.append("app_window_opened")
        except Exception:
            pass
        return reasons

    def _evaluate(self, session: SharedSession) -> list[str]:
        if session.is_full_display():
            try:
                with self._op_lock:
                    self._adopt_new_pid_windows(session)
            except Exception:
                pass
        reasons = self._yield_reasons(session)
        with self._lock:
            if reasons == ["window_lost"]:
                session.state, session.state_reason = "lost", "window_lost"
            elif reasons:
                session.state, session.state_reason = "yielded", ",".join(reasons)
            else:
                session.state, session.state_reason = "active", ""
        return reasons

    def _require_active(self, session: SharedSession, *, mutating: bool) -> int:
        if mutating and session.scope != "interact":
            raise WMISError(
                SHARE_READ_ONLY,
                "This window was shared for observation only.",
                hint="Ask the user to approve ShareWindow with scope='interact'.",
            )
        reasons = self._evaluate(session)
        if not reasons:
            hwnd = session.hwnd
            if not api.is_window(hwnd):
                raise WMISError(WINDOW_LOST, "The shared window no longer exists.")
            return hwnd
        if "window_lost" in reasons:
            raise WMISError(WINDOW_LOST, "The shared window was closed or can no longer be identified uniquely.")
        if "window_hidden" in reasons:
            raise WMISError(WINDOW_NOT_RENDERABLE, "The shared window is hidden or minimized; AI will not restore or show the user's window.", hint="The user can bring the window back; AI yields while it is hidden or minimized.")
        if "foreign_window_on_display" in reasons:
            raise WMISError(WINDOW_YIELDED, "Another process's window is on the shared virtual display; it is never clicked, so AI yields.", hint="Close or move the other app's window away from the shared virtual display, then retry.", details={"reasons": reasons})
        if "target_foreground" in reasons:
            raise WMISError(WINDOW_YIELDED, "The shared window (or another window of the same app) is in the foreground; AI yields to the user.", hint="AI will continue automatically once the user switches away and input is idle.", details={"reasons": reasons})
        if "user_input_recent" in reasons:
            raise WMISError(WINDOW_YIELDED, "The user is actively using the mouse or keyboard; AI yields.", hint="Retry after the user has been idle briefly.", details={"reasons": reasons})
        if "geometry_changed" in reasons:
            raise WMISError(WINDOW_YIELDED, "The shared window moved or resized; coordinates are stale.", hint="Call Snapshot again for the shared target.", details={"reasons": reasons})
        if "app_window_opened" in reasons:
            if session.is_full_display():
                raise WMISError(WINDOW_YIELDED, "The shared app opened a new window that could not be moved onto the shared virtual display.", hint="Call Snapshot(target=...) to refresh, or close the extra window on the physical desktop.", details={"reasons": reasons})
            raise WMISError(WINDOW_YIELDED, "The shared app opened a new top-level window; AI yields until it calls Snapshot again.", hint="Call Snapshot(target=...) to acknowledge the new window and refresh labels.", details={"reasons": reasons})
        raise WMISError(WINDOW_YIELDED, "AI yields to the user.", details={"reasons": reasons})

    def _after_action(self, session: SharedSession) -> dict[str, Any]:
        # Give the posted message a moment to be processed so an app popup / focus
        # reaction is visible to the post-action guard.
        time.sleep(0.12)
        reasons = self._evaluate(session)
        session.last_action_at = time.time()
        if reasons:
            return {"yielded_after": True, "state": session.state, "state_reason": session.state_reason}
        return {"yielded_after": False, "state": session.state, "state_reason": ""}

    def status_snapshot(self) -> dict[str, Any]:
        # Settle an expired pending request first so the returned sessions already
        # include an auto-approved share.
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
            "mode": "shared-real-desktop",
            "yield_idle_ms": self.settings.shared_yield_idle_ms,
            "pending_request": pending,
            "approval": approval,
            "sessions": public_sessions,
            "vdd_mode": self.settings.vdd_mode,
        }
        if self.settings.vdd_mode != "off":
            status["vdd"] = probe_virtual_display(self.settings)
        return status

    # ------------------------------------------------------------------
    # Capture (real desktop PrintWindow; read-only)
    # ------------------------------------------------------------------
    def _capture_geometry(self, session: SharedSession) -> tuple[int, Any, int, int]:
        hwnd = self._resolve_hwnd(session)
        if hwnd is None:
            with self._lock:
                session.state, session.state_reason = "lost", "window_lost"
            raise WMISError(WINDOW_LOST, "The shared window was closed or can no longer be identified uniquely.")
        if not api.is_window_visible(hwnd) or api.is_iconic(hwnd):
            raise WMISError(WINDOW_NOT_RENDERABLE, "The shared window is hidden or minimized; there is no renderable surface to capture.")
        if session.is_full_display():
            rect_data = (session.vdd_display or {}).get("rect") or {}
            left, top = int(rect_data.get("left", 0)), int(rect_data.get("top", 0))
            right, bottom = int(rect_data.get("right", 0)), int(rect_data.get("bottom", 0))
            w, h = right - left, bottom - top
            if w <= 0 or h <= 0:
                raise WMISError(CAPTURE_UNAVAILABLE, "The shared virtual display has an empty rectangle.")
            return int(hwnd), api.RECT(left, top, right, bottom), int(w), int(h)
        rect = api.get_window_rect(hwnd)
        w, h = rect.width(), rect.height()
        if w <= 0 or h <= 0:
            raise WMISError(CAPTURE_UNAVAILABLE, "The shared window has an empty rectangle.")
        return int(hwnd), rect, int(w), int(h)

    def _capture_top_bgr(self, hwnd: int, rect: Any, w: int, h: int) -> Any:
        data = api.capture_window_bitmap(hwnd, w, h)
        if data is None:
            return None
        import numpy as np

        return np.frombuffer(data, dtype=np.uint8).reshape(h, w, 4)[:, :, :3]

    def _capture_source_bgr(
        self,
        session: SharedSession,
        hwnd: int,
        rect: Any,
        w: int,
        h: int,
    ) -> tuple[Any, Any, str, float | None]:
        """Return (bgr, image_rect, capture_source, frame_age_s).

        Prefer the share's WGC session when present and healthy; otherwise use the
        existing top-level PrintWindow capture.  The image rect always describes what
        image pixel (0, 0) maps to on screen (WGC excludes the invisible DWM borders).
        """
        wgc = session.wgc_session
        if session.is_full_display():
            if wgc is not None:
                try:
                    if not wgc.closed and wgc.error is None:
                        frame = wgc.latest_frame(max_age_s=None)
                        if (
                            frame is not None
                            and frame.width > 0
                            and frame.height > 0
                            and frame.width == w
                            and frame.height == h
                        ):
                            with self._lock:
                                session.capture_backend = "wgc-monitor"
                            return frame.bgr, rect, "wgc-monitor", round(max(0.0, time.time() - frame.timestamp), 3)
                    with self._lock:
                        session.capture_backend = "printwindow"
                        if not session.fallback_reason:
                            session.fallback_reason = "wgc_monitor_closed"
                except Exception:
                    pass
            # Degraded fallback: capture only the anchor window with PrintWindow.
            try:
                win_rect = api.get_window_rect(hwnd)
                ww, wh = win_rect.width(), win_rect.height()
                bgr = self._capture_top_bgr(hwnd, win_rect, ww, wh) if ww > 0 and wh > 0 else None
            except Exception:
                bgr = None
            with self._lock:
                session.capture_backend = "printwindow"
                if not session.fallback_reason:
                    session.fallback_reason = "wgc_monitor_closed"
            return bgr, win_rect if bgr is not None else rect, "printwindow", None
        if wgc is not None:
            try:
                if not wgc.closed and wgc.error is None:
                    frame = wgc.latest_frame(max_age_s=None)
                    if frame is not None and frame.width > 0 and frame.height > 0:
                        try:
                            ext = api.get_extended_frame_bounds(hwnd)
                        except Exception:
                            ext = None
                        if ext is not None and ext.width() == frame.width and ext.height() == frame.height:
                            image_rect = ext
                        else:
                            dx = max(0, (w - frame.width) // 2)
                            dy = max(0, (h - frame.height) // 2)
                            image_rect = api.RECT(rect.left + dx, rect.top + dy, rect.left + dx + frame.width, rect.top + dy + frame.height)
                        with self._lock:
                            session.capture_backend = "wgc"
                        return frame.bgr, image_rect, "wgc", round(max(0.0, time.time() - frame.timestamp), 3)
                else:
                    with self._lock:
                        session.capture_backend = "printwindow"
                        if session.placement == "virtual" and not session.fallback_reason:
                            session.fallback_reason = "wgc_session_closed"
            except Exception:
                pass
        bgr = self._capture_top_bgr(hwnd, rect, w, h)
        with self._lock:
            session.capture_backend = "printwindow"
            if session.placement == "virtual" and not session.fallback_reason:
                session.fallback_reason = "wgc_session_closed"
        return bgr, rect, "printwindow", None

    def _capture(self, session: SharedSession) -> dict[str, Any]:
        hwnd, rect, w, h = self._capture_geometry(session)
        t0 = time.perf_counter()
        bgr, image_rect, capture_source, frame_age_s = self._capture_source_bgr(session, hwnd, rect, w, h)
        if bgr is None:
            raise WMISError(CAPTURE_UNAVAILABLE, "PrintWindow could not capture the shared window.")
        meta_w, meta_h = int(bgr.shape[1]), int(bgr.shape[0])
        try:
            import cv2

            std = float(bgr.std())
            ok, encoded = cv2.imencode(".png", bgr)
            if not ok:
                raise RuntimeError("PNG encode failed")
            png = encoded.tobytes()
        except Exception as exc:  # noqa: BLE001
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to encode shared-window capture: {exc}") from exc
        title = api.get_window_text(hwnd)
        with self._lock:
            if title:
                session.title = title
            title = session.title
            placement = session.placement
            share_mode = session.share_mode if placement == "virtual" else "window"
            display_device = str((session.vdd_display or {}).get("device", "")) if session.vdd_display else ""
            display_rect = dict((session.vdd_display or {}).get("rect") or {})
            monitor_index = int(session.vdd_monitor_index or 0)
            fallback_reason = session.fallback_reason
        route = ROUTE_SHARED_VDD if placement == "virtual" and capture_source in {"wgc", "wgc-monitor"} else ROUTE_SHARED_DESKTOP
        full_display_capture = capture_source == "wgc-monitor" and share_mode == "virtual-display"
        allowed_windows = self._allowed_display_windows(session) if full_display_capture else []
        meta = {
            "source": "shared",
            "route": route,
            "route_name": _route_name(route),
            "limitations": _limitations_for(route),
            "fallback_reason": fallback_reason,
            "share_id": session.share_id,
            "window_id": session.window_id,
            "title": title,
            "exe": session.exe,
            "pid": session.pid,
            "rect": image_rect.to_dict(),
            "origin_x": int(image_rect.left),
            "origin_y": int(image_rect.top),
            "width": meta_w,
            "height": meta_h,
            "capture_width": meta_w,
            "capture_height": meta_h,
            "scale": 1.0,
            "uniform": bool(std < 1.0),
            "occluded": False if full_display_capture else _window_occluded(hwnd),
            "capture_source": capture_source,
            "capture_backend": capture_source,
            "placement": placement,
            "share_mode": share_mode if share_mode == "virtual-display" and full_display_capture else "window",
            "virtual_display": placement == "virtual",
            "display_device": display_device,
            "display_rect": display_rect,
            "monitor_index": monitor_index if full_display_capture else 0,
            "allowed_windows": allowed_windows,
            "frame_age_ms": None if frame_age_s is None else round(frame_age_s * 1000, 1),
            "capture_ms": round((time.perf_counter() - t0) * 1000, 1),
            "captured_at": time.time(),
            "windows": [],
        }
        return {"meta": meta, "data": png}

    def preview_raw(
        self,
        share_id: str,
        *,
        max_width: int | None = None,
        max_height: int | None = None,
    ) -> dict[str, Any]:
        """Read-only preview capture scaled into a fitting box (raw BGR ndarray)."""
        session = self._get_session(share_id)
        self._evaluate(session)
        hwnd, rect, w, h = self._capture_geometry(session)
        try:
            import cv2

            bgr, image_rect, capture_source, frame_age_s = self._capture_source_bgr(session, hwnd, rect, w, h)
            if bgr is None:
                raise RuntimeError("PrintWindow could not capture the shared window")
            meta_w, meta_h = int(bgr.shape[1]), int(bgr.shape[0])
            box_w = int(max_width) if max_width else meta_w
            box_h = int(max_height) if max_height else meta_h
            box_w = max(1, box_w)
            box_h = max(1, box_h)
            scale = min(box_w / float(meta_w), box_h / float(meta_h), 1.0)
            pw = max(1, int(round(meta_w * scale)))
            ph = max(1, int(round(meta_h * scale)))
            if (pw, ph) != (meta_w, meta_h):
                bgr = cv2.resize(bgr, (pw, ph), interpolation=cv2.INTER_AREA)
        except WMISError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to prepare shared preview frame: {exc}") from exc
        title = api.get_window_text(hwnd)
        with self._lock:
            if title:
                session.title = title
            title = session.title
            scope = session.scope
            state = session.state
            state_reason = session.state_reason
            pointer = dict(session.pointer)
            placement = session.placement
            share_mode = session.share_mode if placement == "virtual" else "window"
            display_device = str((session.vdd_display or {}).get("device", "")) if session.vdd_display else ""
            display_rect = dict((session.vdd_display or {}).get("rect") or {})
            fallback_reason = session.fallback_reason
        route = ROUTE_SHARED_VDD if placement == "virtual" and capture_source in {"wgc", "wgc-monitor"} else ROUTE_SHARED_DESKTOP
        full_display_capture = capture_source == "wgc-monitor" and share_mode == "virtual-display"
        preview_meta = {
            "source": "shared",
            "route": route,
            "route_name": _route_name(route),
            "limitations": _limitations_for(route),
            "fallback_reason": fallback_reason,
            "share_id": session.share_id,
            "window_id": session.window_id,
            "title": title,
            "exe": session.exe,
            "pid": session.pid,
            "scope": scope,
            "state": state,
            "state_reason": state_reason,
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
            "occluded": False if full_display_capture else bool(_window_occluded(hwnd)),
            "capture_source": capture_source,
            "capture_backend": capture_source,
            "placement": placement,
            "share_mode": share_mode if share_mode == "virtual-display" and full_display_capture else "window",
            "virtual_display": placement == "virtual",
            "display_device": display_device,
            "display_rect": display_rect,
            "frame_age_ms": None if frame_age_s is None else round(frame_age_s * 1000, 1),
            "captured_at": time.time(),
            "windows": [],
            "degraded_windows": [],
        }
        return {"meta": preview_meta, "bgr": bgr}

    def preview_jpeg(
        self,
        share_id: str,
        *,
        max_width: int | None = None,
        max_height: int | None = None,
        quality: int = 70,
    ) -> dict[str, Any]:
        """Read-only preview frame for the monitor window (direct BGR -> JPEG; never mutates).

        ``max_width`` / ``max_height`` form a fitting box (the same PREVIEW_RESOLUTIONS
        tiers used for the hidden desktop): the shared window is scaled to fit without
        cropping or stretching and is never upscaled beyond its native size.
        """
        try:
            import cv2
        except Exception as exc:  # noqa: BLE001
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to encode shared preview frame: {exc}") from exc
        raw = self.preview_raw(share_id, max_width=max_width, max_height=max_height)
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
            raise WMISError(CAPTURE_UNAVAILABLE, f"Failed to encode shared preview frame: {exc}") from exc
        return {"meta": raw["meta"], "data": jpeg}

    @staticmethod
    def _allowed_windows_lines(meta: dict[str, Any]) -> list[str]:
        windows = meta.get("allowed_windows") or []
        if not windows:
            return ["Allowed windows on shared display: (none)"]
        lines = ["Allowed windows on shared display (z-order, top first):"]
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

    def screenshot(self, share_id: str) -> dict[str, Any]:
        with self._op_lock:
            session = self._get_session(share_id)
            self._evaluate(session)
            result = self._capture(session)
            meta = result["meta"]
            full_display = meta.get("share_mode") == "virtual-display"
            lines = [
                (
                    "Shared Virtual Display Screenshot (Route 3 full-screen, user-owned; read-only)"
                    if full_display
                    else "Shared Window Screenshot (real desktop, user-owned; background observation)"
                ),
                f"Route: {meta.get('route_name')} — capture={meta.get('capture_backend')}"
                + (f" (fallback: {meta.get('fallback_reason')})" if meta.get("fallback_reason") else ""),
                f"Share: {session.share_id}  Window: {session.title!r} ({session.exe})  State: {session.state}"
                + (f" [{session.state_reason}]" if session.state_reason else ""),
                f"Screenshot Size: {meta['width']}x{meta['height']}  Origin: ({meta['origin_x']},{meta['origin_y']}) — image pixel (0, 0) is screen coordinate ({meta['origin_x']},{meta['origin_y']}).",
                f"Rect: {meta['rect']}",
            ]
            if full_display:
                lines.extend(
                    [
                        f"Shared virtual display: {meta.get('display_device', '')} — whole-screen share (share_mode=virtual-display, capture={meta.get('capture_source')}, monitor_index={meta.get('monitor_index')})",
                        *self._allowed_windows_lines(meta),
                        FULL_DISPLAY_INPUT_NOTE,
                    ]
                )
            else:
                if meta.get("virtual_display"):
                    lines.append(
                        f"Virtual display: {meta.get('display_device', '')} (placement={meta.get('placement')}, share_mode={meta.get('share_mode')}, capture={meta.get('capture_source')})"
                    )
                lines.append(SHARED_INPUT_NOTE)
            if meta.get("route") == ROUTE_SHARED_DESKTOP and meta.get("limitations"):
                lines.append("Route 2 limitations: " + "; ".join(meta.get("limitations") or []))
            if meta.get("uniform"):
                lines.append("Capture warning: the captured bitmap is uniform (the app may not have painted yet).")
            if meta.get("occluded"):
                lines.append(
                    "Occlusion note: other windows cover the shared window at its client center. "
                    "Observation still uses PrintWindow and background messages still go to the shared window."
                )
            return {"meta": meta, "data": result["data"], "text": "\n".join(lines)}

    # ------------------------------------------------------------------
    # Snapshot (capture + read-only UIA tree)
    # ------------------------------------------------------------------
    def _snapshot_uia_full_display(self, session: SharedSession, meta: dict[str, Any]) -> dict[str, Any]:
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
            node_prefix = f"{session.share_id}-{w_hwnd:x}"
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
                failed.append({"share_id": session.share_id, "hwnd": w_hwnd, "reason": str(exc)})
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

    def snapshot(self, share_id: str, *, use_annotation: bool = True) -> dict[str, Any]:
        from windows_mcp_isolated.compat.snapshot_format import annotate_and_label

        with self._op_lock:
            session = self._get_session(share_id)
            self._evaluate(session)
            captured = self._capture(session)
            meta = dict(captured["meta"])
            hwnd = session.hwnd
            full_display = meta.get("share_mode") == "virtual-display"
            client_rect = _client_screen_rect(hwnd)
            if full_display:
                uia_state = self._snapshot_uia_full_display(session, meta)
            else:
                uia_state = self._uia_worker().call(
                    lambda auto, mod: _snapshot_walk(
                        auto,
                        mod,
                        hwnd=hwnd,
                        share_id=session.share_id,
                        window_title=session.title,
                        client_rect=client_rect,
                        max_nodes=400,
                        timeout_s=self.settings.shared_uia_timeout,
                    ),
                    timeout=self.settings.shared_uia_timeout + 2.0,
                )
            meta["failed_windows"] = uia_state.get("failed_windows") or []
            png_out, labels, _text = annotate_and_label(
                png_bytes=captured["data"],
                meta=meta,
                uia_state=uia_state,
                use_annotation=bool(use_annotation),
            )
            with self._lock:
                session.labels = dict(labels)
                # Keep the live window rect as the yield baseline; WGC metadata rect may
                # be the slightly smaller visible frame bounds (invisible borders excluded).
                session.rect = _rect_dict(hwnd)
                session.uia_interactive = len(labels)
                # A fresh Snapshot acknowledges any new app windows, clearing app_window_opened.
                session.top_windows = _same_pid_top_windows(session.pid)
            self._evaluate(session)
            with self._lock:
                state = session.state
                state_reason = session.state_reason
            lines = [
                (
                    "Shared Virtual Display Snapshot (Route 3 full-screen, user-owned; read-only)"
                    if full_display
                    else "Shared Window Snapshot (real desktop, user-owned; background observation)"
                ),
                f"Route: {meta.get('route_name')} — capture={meta.get('capture_backend')}"
                + (f" (fallback: {meta.get('fallback_reason')})" if meta.get("fallback_reason") else ""),
                f"Share: {session.share_id}  Window: {session.title!r} ({session.exe})  PID: {session.pid}  Scope: {session.scope}  State: {state}"
                + (f" [{state_reason}]" if state_reason else ""),
                f"Screenshot Size: {meta['width']}x{meta['height']}  Origin: ({meta['origin_x']},{meta['origin_y']}) — image pixel (0, 0) is screen coordinate ({meta['origin_x']},{meta['origin_y']}); use those screen coordinates with target='shared:{session.share_id}'.",
            ]
            if full_display:
                lines.extend(
                    [
                        f"Shared virtual display: {meta.get('display_device', '')} — whole-screen share (share_mode=virtual-display, capture={meta.get('capture_backend')}, monitor_index={meta.get('monitor_index')})",
                        "Client areas: per-window client areas only are annotated; title bars / window buttons are excluded.",
                        *self._allowed_windows_lines(meta),
                    ]
                )
            else:
                lines.append(f"Client Area: {client_rect[0]},{client_rect[1]} - {client_rect[2]},{client_rect[3]} (only client-area content is shared; title bar / window buttons are excluded)")
            lines.append("")
            if meta.get("route") == ROUTE_SHARED_DESKTOP and meta.get("limitations"):
                lines.append("Route 2 limitations: " + "; ".join(meta.get("limitations") or []))
            if meta.get("occluded"):
                lines.append(
                    "Occlusion note: other windows cover the shared window at its client center. "
                    "Observation still uses PrintWindow and background messages still go to the shared window "
                    "(an occluded app may throttle repaint or ignore posted input)."
                )
            if meta.get("occluded"):
                lines.append("")
            if labels:
                lines.append("Interactive / Scrollable Elements (label -> target):")
                for index in sorted(labels):
                    item = labels[index]
                    center = (item.get("x"), item.get("y"))
                    rect = item.get("rect") or {}
                    extra = ""
                    lines.append(
                        f"[{index}] {item.get('control_type')} name={item.get('name')!r} center={center} "
                        f"rect=({rect.get('left')},{rect.get('top')},{rect.get('right')},{rect.get('bottom')}) enabled={item.get('enabled')}{extra}"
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
            lines.append(FULL_DISPLAY_INPUT_NOTE if full_display else SHARED_INPUT_NOTE)
            return {
                "meta": meta,
                "data": png_out,
                "text": "\n".join(lines),
                "labels": dict(labels),
                "uia_interactive": len(labels),
            }

    # ------------------------------------------------------------------
    # Input: posted/sent window messages only (never activation, never physical input)
    # ------------------------------------------------------------------
    def resolve_label(self, share_id: str, label: int) -> dict[str, Any]:
        session = self._get_session(share_id)
        with self._lock:
            entry = session.labels.get(int(label))
        if entry is None:
            raise WMISError(LABEL_NOT_FOUND, f"Label {label} was not found in the last Snapshot of share {share_id!r}.")
        if session.state == "yielded" and "geometry_changed" in session.state_reason:
            raise WMISError(LABEL_STALE, "The shared window moved or resized; call Snapshot again before using labels.")
        return dict(entry)

    def _target_at(self, session: SharedSession, hwnd: int, x: int, y: int, *, require_client: bool = True) -> int:
        """Return the deepest child of the shared window at (x, y).

        Occlusion never blocks input: posted messages go straight to the shared window's
        HWND without consulting z-order, so other windows covering the point are ignored
        here. Only the shared window's own bounds and client area are enforced; the child
        lookup walks the shared window's own children (skipping transparent/invisible/
        disabled ones), not desktop z-order.

        For Route 3 full-display sharing (``share_mode='virtual-display'``) the point is
        first validated against the shared virtual display rect, then hit-tested by
        z-order among visible top-level windows on that display: only allowed windows
        (approved PIDs + owner/owned chains) may receive posted input, and another
        process's covering window makes the click fail explicitly.
        """
        if session.is_full_display():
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
                        hit = 0  # desktop / taskbar: treat as blank area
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
            if not self._is_window_allowed(session, hit):
                try:
                    foreign_pid = int(api.get_window_pid(hit))
                    foreign_class = api.get_class_name(hit)
                except Exception:
                    foreign_pid, foreign_class = 0, ""
                raise WMISError(
                    UNSUPPORTED_INTERACTION,
                    "The point is covered by a window from another process that is not part of this share; posted input was not sent.",
                    details={
                        "point": [int(x), int(y)],
                        "covering_hwnd": hit,
                        "covering_pid": foreign_pid,
                        "covering_class": foreign_class,
                    },
                )
            if require_client:
                client = _client_screen_rect(hit)
                if not _point_in_rect(int(x), int(y), client):
                    raise WMISError(
                        UNSUPPORTED_INTERACTION,
                        "Shared virtual-display actions only target client areas; title bar and window buttons stay under the user's control.",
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
        rect = api.get_window_rect(hwnd).to_dict()
        if not _point_in_rect(x, y, (rect["left"], rect["top"], rect["right"], rect["bottom"])):
            raise WMISError(UNSUPPORTED_INTERACTION, "The point is outside the shared window.")
        if require_client:
            client = _client_screen_rect(hwnd)
            if not _point_in_rect(x, y, client):
                raise WMISError(UNSUPPORTED_INTERACTION, "Shared windows only accept client-area actions; title bar and window buttons stay under the user's control.")
        # Descend only inside the shared root window's own child tree (never the desktop
        # z-order), skipping transparent/disabled/invisible children: Chromium's
        # "Intermediate D3D Window" is WS_EX_TRANSPARENT and ignores input, while its
        # parent Chrome_WidgetWin_1 handles posted mouse messages. Classic controls
        # (button/edit/...) are visible non-transparent children and still receive them.
        current = hwnd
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

    def click(self, share_id: str, x: int, y: int, *, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        if button not in {"left", "right", "middle"}:
            raise ValueError("button must be 'left', 'right' or 'middle'")
        if clicks < 0:
            raise ValueError("clicks must be 0 or more")
        with self._op_lock:
            session = self._get_session(share_id)
            hwnd = self._require_active(session, mutating=True)
            target = self._target_at(session, hwnd, int(x), int(y))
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
                "share_id": session.share_id,
                "screen_point": [int(x), int(y)],
                **after,
            }
            if after.get("yielded_after"):
                if "app_window_opened" in str(after.get("state_reason") or ""):
                    result["note"] = "The target app opened a new window after this action; AI now yields. Call Snapshot again to acknowledge it."
                else:
                    result["note"] = "The target app moved itself to the foreground after this action; AI now yields."
            else:
                result["note"] = "Posted message to the shared window; the physical cursor and keyboard were not touched. Verify the result with a fresh Snapshot."
            return result

    def type_text(
        self,
        share_id: str,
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
            session = self._get_session(share_id)
            hwnd = self._require_active(session, mutating=True)
            self._update_pointer(session, int(x), int(y), action="type", down=False, press=False)
            target = self._target_at(session, hwnd, int(x), int(y))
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
                # Post UTF-16 code units as WM_CHAR. Custom-drawn apps often ignore posted chars.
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
                "share_id": session.share_id,
                "target_class": cls,
                **after,
            }
            if note:
                result["note"] = note
            if after.get("yielded_after"):
                if "app_window_opened" in str(after.get("state_reason") or ""):
                    tail = " The target app opened a new window; AI now yields. Call Snapshot again to acknowledge it."
                else:
                    tail = " The target app moved itself to the foreground; AI now yields."
                result["note"] = (result.get("note", "") + tail).strip()
            return result

    def scroll(self, share_id: str, x: int, y: int, *, horizontal: bool = False, delta: int = -120) -> dict[str, Any]:
        with self._op_lock:
            session = self._get_session(share_id)
            hwnd = self._require_active(session, mutating=True)
            self._update_pointer(session, int(x), int(y), action="scroll", down=False, press=False)
            target = self._target_at(session, hwnd, int(x), int(y))
            lparam = self._mouse_lparam(int(x), int(y))
            wparam = (int(delta) & 0xFFFF) << 16
            msg = api.WM_MOUSEHWHEEL if horizontal else api.WM_MOUSEWHEEL
            ok = api.post_message(target, msg, wparam, lparam)
            after = self._after_action(session)
            return {
                "ok": bool(ok),
                "method": "post_wm_mousewheel",
                "verified": "unverified",
                "share_id": session.share_id,
                "target_class": api.get_class_name(target),
                **after,
            }

    # ------------------------------------------------------------------
    # Text helpers for tools
    # ------------------------------------------------------------------
    @staticmethod
    def describe_click_result(result: dict[str, Any]) -> str:
        state = result.get("state") or "active"
        verified = result.get("verified", "unverified")
        text = (
            f"Posted {result.get('method')} to shared window {result.get('share_id')} at "
            f"screen point {result.get('screen_point')} (state: {state}; result: {verified})."
        )
        if result.get("note"):
            text += f" {result['note']}"
        return text
