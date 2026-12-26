"""VirtualDesktop tool: Route 3 virtual-desktop (VDD) permission, not a window share.

AI can request virtual-desktop permission, ask the user to migrate existing windows
onto the already authorized virtual desktop, inspect status, list candidates and
release it; the user approves/denies/revokes in the monitor window or the
token-protected local control API.  After approval use ``target="vdd"`` with
Screenshot / Snapshot / Click / Type / Scroll / Move.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import INVALID_ARGUMENT, VDD_RESTORE_FAILED, WMISError
from windows_mcp_isolated.tools._helpers import run_action


def _lifecycle_payload(session: Any) -> dict[str, Any]:
    """Best-effort VDD lifecycle/device-gate status for list/status results."""
    try:
        status_fn = getattr(session, "status", None)
        if callable(status_fn):
            full = status_fn()
            if isinstance(full, dict):
                vdd = full.get("vdd")
                if isinstance(vdd, dict):
                    return vdd
    except Exception:
        pass
    lifecycle = getattr(session, "display_lifecycle", None)
    status_fn = getattr(lifecycle, "status", None)
    if callable(status_fn):
        try:
            res = status_fn()
            if isinstance(res, dict):
                return res
        except Exception:
            pass
    return {}


def _enrich_vdd_error(exc: WMISError) -> WMISError:
    """Append the helper install hint to VDD_UNAVAILABLE failures when device gating is involved."""
    if exc.code != VDD_UNAVAILABLE:
        return exc
    from windows_mcp_isolated.controller.vdd_device import INSTALL_HINT

    hint = str(exc.hint or "")
    if "install-vdd-device-helper" in hint:
        return exc
    gate: dict[str, Any] = {}
    try:
        details = exc.details if isinstance(exc.details, dict) else {}
        candidate = details.get("device_gate") or (details.get("lifecycle") or {}).get("device_action")
        gate = candidate if isinstance(candidate, dict) else {}
    except Exception:
        gate = {}
    error_text = str(exc.message or "") + " " + str(gate.get("error") or "")
    if gate.get("hint") or any(word in error_text.lower() for word in ("helper", "device gate", "pnp")):
        suffix = str(gate.get("hint") or INSTALL_HINT)
        hint = (hint + " " + suffix).strip() if hint else suffix
        return WMISError(exc.code, exc.message, details=exc.details, retryable=exc.retryable, hint=hint)
    return exc


def register(mcp: Any) -> None:
    @mcp.tool(
        name="VirtualDesktop",
        description=(
            "Route 3 虚拟桌面VDD (VDD) virtual-desktop permission. Unlike ShareWindow (Route 2 共享桌面, window-level "
            "PrintWindow sharing; Route 1 隔离桌面 is the hidden isolated desktop), "
            "this requests permission to use the WHOLE virtual display as the AI workspace: the signed MttVDD virtual "
            "monitor is captured full-screen with WGC; the physical primary screen is never captured. After the user "
            "approves virtual-desktop permission (scope='observe' or 'interact'), all non-shell windows on that virtual "
            "display (any process) are part of the authorized workspace and may be observed and receive posted input "
            "(z-order routed, client area only); physical input, system clipboard and UIA writes are never used and "
            "user foreground focus on the physical desktop is not stolen. AI may migrate any user window onto the "
            "virtual desktop immediately (attach_window requires no second confirmation), including minimized/hidden "
            "windows, which are restored directly onto the virtual display while their original placement is recorded "
            "in the journal and restored on release/revoke. Migrated windows that are minimized/hidden are re-shown on "
            "the virtual display automatically unless AI explicitly minimized them via minimize_window. Same-app windows "
            "newly opened on the physical desktop are auto-migrated to the virtual desktop. "
            "The display only exists while the IsolCUA monitor is running (WMIS_VDD_LIFECYCLE=monitor); a request "
            "surfaces the monitor window and attaches the virtual display. "
            "Actions: request (ask the user for virtual-desktop permission; scope='observe' default or 'interact' for "
            "posted input; reason optional; window_id optional or window_ids=[...] batch to also migrate those windows, "
            "otherwise an empty virtual desktop is shared; approved automatically after the consent countdown unless the "
            "USER denies), "
            "attach_window (immediately migrate/authorize any user window inside the already approved virtual "
            "desktop; no second confirmation; minimized/hidden windows are restored onto the VDD; window_id or "
            "window_ids=[...] batch returns per-window results), "
            "detach_window (return migrated window(s) listed in moved_windows back to their original physical "
            "placement while the virtual desktop session stays active; window_id or window_ids=[...] batch; "
            "AI-launched windows and windows not migrated from the physical desktop cannot be returned individually - "
            "use close_window or release/收回虚拟桌面 instead), "
            "minimize_window / maximize_window / restore_window / close_window (window-level operations on a window on "
            "the virtual desktop via posted WM_SYSCOMMAND / WM_CLOSE; requires window_id), "
            "launch (in an approved scope='interact' active session, start an app directly on the virtual display: "
            "provide executable (absolute .exe) or name, optional args/cwd, or folder_path for Explorer; the process "
            "starts hidden, its new top-level windows are placed on the VDD and shown with SW_SHOWNOACTIVATE without "
            "stealing physical foreground focus; returns windows/launched_pids/stages/flash_observed; flash_observed=true "
            "is reported honestly if the app became visible on the physical screen first; timeout/placement failure "
            "cleans up the newly spawned process tree via a non-kill-on-close job; Explorer is never killed; launched "
            "windows are tracked as launched_windows and left running on release, not closed), "
            "list (window candidates + status; read-only), status (pending request, approval audit, active virtual "
            "desktop sessions with display/allowed windows/moved windows/launched_windows/limitations), release (AI gives up the "
            "virtual desktop and restores every migrated window; on restore failure returns VDD_RESTORE_FAILED and "
            "keeps a restore_failed session that can be retried). "
            "Release/revoke semantics: the virtual display is detached immediately once no VDD request/approval/active "
            "session remains; migrated windows are restored to their original placement/rect; AI-launched windows and "
            "processes are NOT closed and are left for Windows to move to the physical desktop. "
            "Device lifecycle: while Route 3 is idle the VDD PnP device is disabled through a restricted local helper "
            "(installed once by the user from an elevated PowerShell) so Win+P/reboot cannot re-enable the dormant "
            "virtual monitor; if the helper is unavailable, WMIS_VDD_DEVICE_GATE=auto (default) falls back to "
            "topology-only lifecycle and status/list expose device_gate (gate_mode=topology-fallback + hint). "
            "Detach/disable order is always: restore migrated windows -> detach display topology -> disable PnP device; "
            "restore_failed sessions keep the virtual display and device enabled for retry. "
            "After approval use target='vdd' with Screenshot/Snapshot/Click/Type/Scroll/Move/Shortcut/Clipboard. "
            "Only posted/sent window messages are used for input (no UIA writes, no physical cursor/keyboard); the VDD "
            "clipboard is session-private by default and only Clipboard(..., use_system_clipboard=True) explicitly opts "
            "into a temporary saved/restored system clipboard text."
        ),
        annotations=ToolAnnotations(
            title="VirtualDesktop",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def virtual_desktop_tool(
        action: Literal[
            "request",
            "attach_window",
            "detach_window",
            "minimize_window",
            "maximize_window",
            "restore_window",
            "close_window",
            "launch",
            "list",
            "status",
            "release",
        ],
        scope: Literal["observe", "interact"] = "observe",
        reason: str | None = None,
        window_id: str | None = None,
        window_ids: list[str] | str | None = None,
        session_id: str | None = None,
        executable: str | None = None,
        name: str | None = None,
        args: list[str] | str | None = None,
        cwd: str | None = None,
        folder_path: str | None = None,
        wait_timeout: float = 10.0,
    ) -> dict[str, Any]:
        session = get_session()

        def _do() -> dict[str, Any]:
            manager = session.virtual_desktop
            try:
                if action == "request":
                    from windows_mcp_isolated.controller.virtual_desktop_manager import normalize_window_ids

                    normalize_window_ids(window_id, window_ids)  # validate input before any device/display work
                    prepared = False
                    prepare = getattr(session, "prepare_virtual_desktop", None)
                    if callable(prepare):
                        prepare()
                        prepared = True
                    request_kwargs: dict[str, Any] = {
                        "scope": scope,
                        "reason": reason or "",
                        "window_id": window_id or None,
                    }
                    if window_ids is not None:
                        request_kwargs["window_ids"] = window_ids
                    try:
                        return manager.request_virtual_desktop(**request_kwargs)
                    except Exception as exc:
                        if prepared:
                            cleanup = getattr(session, "cleanup_prepared_virtual_desktop", None)
                            if callable(cleanup):
                                cleanup()
                        if isinstance(exc, WMISError):
                            raise _enrich_vdd_error(exc) from exc
                        raise
                if action == "attach_window":
                    if window_ids is not None:
                        return manager.attach_window(window_ids=window_ids, scope=scope, reason=reason or "")
                    if not window_id:
                        raise ValueError("window_id is required for VirtualDesktop(action='attach_window')")
                    return manager.attach_window(window_id, scope=scope, reason=reason or "")
                if action in {"minimize_window", "maximize_window", "restore_window", "close_window"}:
                    if not window_id:
                        raise ValueError(f"window_id is required for VirtualDesktop(action={action!r})")
                    return manager.window_action(session_id or None, action, window_id)
                if action == "detach_window":
                    if window_ids is not None:
                        return manager.detach_window(
                            window_ids=window_ids,
                            session_id=session_id or None,
                            source="ai",
                        )
                    if not window_id:
                        raise ValueError("window_id is required for VirtualDesktop(action='detach_window')")
                    return manager.detach_window(window_id, session_id=session_id or None)
                if action == "launch":
                    parsed_args: list[str] | None
                    if args is None:
                        parsed_args = None
                    elif isinstance(args, list):
                        if not all(isinstance(item, str) for item in args):
                            raise ValueError("args must be a list of strings")
                        parsed_args = args
                    elif isinstance(args, str):
                        parsed = json.loads(args)
                        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
                            raise ValueError("args must be a list of strings")
                        parsed_args = parsed
                    else:
                        raise ValueError("args must be a list of strings")
                    return manager.launch(
                        executable=executable,
                        name=name,
                        args=parsed_args,
                        cwd=cwd,
                        folder_path=folder_path,
                        wait_timeout=wait_timeout,
                        session_id=session_id or None,
                    )
                if action == "list":
                    candidates = session.shared.list_candidates()
                    state = manager.status_snapshot()
                    lifecycle = _lifecycle_payload(session)
                    return {
                        "status": "ok",
                        "mode": "virtual-desktop",
                        "virtual_desktop": state,
                        "lifecycle": lifecycle,
                        "device_gate": lifecycle.get("device_gate"),
                        "windows": candidates,
                        "note": (
                            "Call VirtualDesktop(action='request', scope='observe'|'interact', window_id=...) to ask the "
                            "user for virtual-desktop permission; use attach_window to migrate additional existing windows "
                            "into an already authorized virtual desktop. The request surfaces the monitor window and is "
                            "auto-approved after the consent countdown unless the user denies it."
                        ),
                    }
                if action == "status":
                    lifecycle = _lifecycle_payload(session)
                    return {
                        "status": "ok",
                        **manager.status_snapshot(),
                        "lifecycle": lifecycle,
                        "device_gate": lifecycle.get("device_gate"),
                    }
                if action == "release":
                    result = manager.release_session(session_id or None)
                    if isinstance(result, dict) and result.get("ok") is False:
                        raise WMISError(
                            VDD_RESTORE_FAILED,
                            "Could not restore every migrated window; the session was kept as restore_failed and can be retried.",
                            details=result,
                            retryable=True,
                            hint="Check VirtualDesktop(action='status') and call release again to retry.",
                        )
                    return result
                raise WMISError(INVALID_ARGUMENT, f"Unknown VirtualDesktop action: {action!r}")
            finally:
                session.notify_state()

        summary = (
            f"action={action}, scope={scope}, window_id={window_id}, window_ids={window_ids}, session_id={session_id}, "
            f"executable={executable}, name={name}, folder_path={folder_path}, "
            f"reason={str(reason or '')[:60]!r}"
        )
        return run_action("VirtualDesktop", summary, _do, session=session)
