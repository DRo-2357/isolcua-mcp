"""Launch applications directly on the Route 3 virtual display (VDD).

The launcher starts the process hidden (``STARTF_USESHOWWINDOW`` + ``SW_HIDE``),
places its first top-level windows onto the virtual display while they are still
hidden, and only then shows them with ``SW_SHOWNOACTIVATE``.  It never calls
``SetForegroundWindow`` / ``BringWindowToTop`` and never sends physical input.

A job object is created for newly spawned processes *only* for cleanup when the
launch itself fails (timeout or placement failure); it is never kill-on-job-close
and the job is not used to close a successfully launched app on release/revoke.
Explorer folder launches may reuse the running shell process and are never killed
or job-terminated; any main-screen flash is reported honestly via
``flash_observed``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from windows_mcp_isolated.controller.window_mover import WindowMoveError, place_new_window_on_display
from windows_mcp_isolated.errors import (
    APPLICATION_LAUNCH_FAILED,
    INVALID_ARGUMENT,
    TIMEOUT,
    UNSUPPORTED_APPLICATION,
    VDD_UNAVAILABLE,
    WMISError,
)
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.runtime.launch import (
    _build_command_line,
    reject_unsupported_executable,
    resolve_executable,
    resolve_launch_name,
)

EXCLUDED_WINDOW_CLASSES = {
    "IME",
    "MSCTFIME UI",
    "Default IME",
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "ApplicationManager_ImmersiveShellWindow",
    "Windows.UI.Core.CoreWindow",
    "EdgeUiInputTopWndClass",
    # Framework helper/message windows that are not the app's real top-level UI:
    "GDI+ Hook Window Class",
    "OleMainThreadWndClass",
    "InputSiteWindowClass",
}
EXPLORER_WINDOW_CLASSES = {"CabinetWClass", "ExploreWClass"}

POLL_INTERVAL_S = 0.015
STABLE_WINDOW_S = 0.3


@dataclass
class LaunchTarget:
    executable: Path
    argv: list[str]
    cwd: str | None
    is_folder: bool = False
    owned_process: bool = True

    @property
    def command_line(self) -> str:
        return _build_command_line([str(self.executable), *self.argv])


def _parse_args(args: list[str] | str | None) -> list[str]:
    if args is None:
        return []
    if isinstance(args, str):
        parsed = json.loads(args)
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise ValueError("args must be a list of strings")
        return parsed
    if isinstance(args, list) and all(isinstance(item, str) for item in args):
        return list(args)
    raise ValueError("args must be a list of strings")


def _explorer_path() -> Path:
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(system_root) / "explorer.exe"
    if candidate.is_file():
        return candidate.resolve()
    found = shutil.which("explorer.exe")
    if found and Path(found).is_file():
        return Path(found).resolve()
    raise WMISError(APPLICATION_LAUNCH_FAILED, "explorer.exe could not be found to open the folder.")


def resolve_launch_target(
    *,
    executable: str | None = None,
    name: str | None = None,
    args: list[str] | str | None = None,
    cwd: str | None = None,
    folder_path: str | None = None,
) -> LaunchTarget:
    """Resolve VirtualDesktop(action='launch') parameters without side effects."""
    folder = str(folder_path).strip() if folder_path is not None else ""
    if folder:
        if executable or name:
            raise WMISError(INVALID_ARGUMENT, "Provide either folder_path or executable/name, not both.")
        if args is not None and _parse_args(args):
            raise WMISError(INVALID_ARGUMENT, "args is not supported together with folder_path.")
        folder_path_obj = Path(folder).expanduser()
        if not folder_path_obj.is_dir():
            raise WMISError(
                APPLICATION_LAUNCH_FAILED,
                f"Folder path does not exist or is not a directory: {folder}",
                details={"folder_path": folder},
            )
        explorer = _explorer_path()
        return LaunchTarget(
            executable=explorer,
            argv=[str(folder_path_obj.resolve())],
            cwd=str(folder_path_obj.resolve()),
            is_folder=True,
            owned_process=False,
        )
    if bool(executable) == bool(name):
        raise WMISError(INVALID_ARGUMENT, "Provide exactly one of executable, name or folder_path.")
    try:
        if executable:
            exe_path = resolve_executable(str(executable))
        else:
            exe_path = resolve_launch_name(str(name))
    except WMISError as exc:
        raise WMISError(
            APPLICATION_LAUNCH_FAILED,
            f"Could not resolve the application to launch: {exc.message}",
            details={"executable": executable, "name": name, "cause": exc.code},
            hint="Pass an absolute classic .exe path, a resolvable application name, or folder_path for Explorer.",
        ) from exc
    if exe_path.name.lower() == "explorer.exe":
        raise WMISError(
            UNSUPPORTED_APPLICATION,
            "Launching explorer.exe directly is not supported; use folder_path to open a folder in Explorer.",
        )
    try:
        reject_unsupported_executable(exe_path)
    except WMISError as exc:
        raise WMISError(APPLICATION_LAUNCH_FAILED, exc.message, details={"executable": str(exe_path), "cause": exc.code}) from exc
    parsed_args = _parse_args(args)
    launch_cwd: str | None
    if cwd is not None:
        cwd_path = Path(str(cwd)).expanduser()
        if not cwd_path.is_dir():
            raise WMISError(INVALID_ARGUMENT, f"Working directory does not exist: {cwd}")
        launch_cwd = str(cwd_path.resolve())
    else:
        launch_cwd = str(exe_path.parent)
    return LaunchTarget(
        executable=exe_path,
        argv=parsed_args,
        cwd=launch_cwd,
        is_folder=False,
        owned_process=True,
    )


def _add_stage(stages: dict[str, float], name: str, started: float) -> None:
    stages[name] = round((time.perf_counter() - started) * 1000.0, 1)


def _is_launch_candidate(
    a: Any,
    hwnd: int,
    *,
    tree_pids: set[int],
    owned: bool,
    fallback_exe_name: str = "",
) -> bool:
    try:
        if not a.is_window(hwnd):
            return False
        cls = str(a.get_class_name(hwnd) or "")
        if cls in EXCLUDED_WINDOW_CLASSES:
            return False
        if owned:
            pid = int(a.get_window_pid(hwnd))
            matched = pid in tree_pids
            if not matched and fallback_exe_name:
                # Windows 11 inbox notepad.exe is an app-activation stub that may hand
                # off to the packaged app and exit with code 0.  Adopt a brand-new
                # top-level window of a process with the same executable name.
                try:
                    exe_path = str(a.get_process_path(pid) or "")
                    exe_name = exe_path.replace("/", "\\").split("\\")[-1].lower()
                    matched = bool(exe_name) and exe_name == fallback_exe_name
                except Exception:
                    matched = False
            if not matched:
                return False
        else:
            if cls not in EXPLORER_WINDOW_CLASSES:
                return False
        exstyle = int(a.get_window_style(hwnd) or 0)
        if exstyle & int(getattr(a, "WS_EX_TOOLWINDOW", 0x80)):
            return False
        try:
            if int(a.get_window_owner(hwnd) or 0) != 0:
                return False
        except Exception:
            pass
        rect = a.get_window_rect(hwnd)
        # Real app windows are larger than a 1x1 helper surface (e.g. GDI+ hook windows).
        if int(rect.width()) <= 1 or int(rect.height()) <= 1:
            return False
        return True
    except Exception:
        return False


def _close_new_windows(a: Any, hwnds: list[int]) -> None:
    for hwnd in list(hwnds):
        try:
            if a.is_window(hwnd):
                a.post_message(hwnd, int(getattr(a, "WM_CLOSE", 0x0010)), 0, 0)
        except Exception:
            pass


def _cleanup_failed_launch(
    a: Any,
    *,
    owned: bool,
    job: int,
    proc_handle: int,
    hwnds: list[int],
) -> None:
    if owned:
        if job:
            try:
                a.terminate_job(job)
            except Exception:
                pass
        if proc_handle:
            try:
                a.terminate_process(proc_handle)
            except Exception:
                pass
        _close_new_windows(a, hwnds)
    else:
        # Never terminate / job-kill explorer.exe (it is the user's shell); close only
        # the windows this launch created.
        _close_new_windows(a, hwnds)


def launch_on_virtual_desktop(
    target: LaunchTarget,
    display: dict[str, Any],
    *,
    wait_timeout: float = 10.0,
    api_mod: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Spawn ``target`` hidden, place its new top-level windows on ``display``, show no-activate."""
    a = api_mod or api
    stages: dict[str, float] = {}
    t_total = clock()
    timeout = max(0.2, float(wait_timeout))
    baseline = {int(h) for h in a.enum_windows()}
    proc_handle = thread_handle = 0
    pid = 0
    job = 0
    owned = bool(target.owned_process)
    created_hwnds: list[int] = []
    windows_out: list[dict[str, Any]] = []
    flash_observed = False
    t_stage = clock()
    try:
        try:
            proc_handle, thread_handle, pid, _tid = a.create_process(
                target.command_line,
                cwd=target.cwd,
                env=None,
                desktop=None,
                flags=int(getattr(a, "CREATE_NEW_PROCESS_GROUP", 0x200)) | int(a.CREATE_UNICODE_ENVIRONMENT),
                show_hidden=True,
            )
            if thread_handle:
                a.close_handle(thread_handle)
                thread_handle = 0
        except Exception as exc:  # noqa: BLE001
            raise WMISError(
                APPLICATION_LAUNCH_FAILED,
                f"CreateProcessW failed for {target.executable}: {exc}",
                details={"executable": str(target.executable), "error": str(exc)},
            ) from exc
        if owned:
            try:
                job = int(a.create_job_object(kill_on_close=False))
                if job and not a.assign_process_to_job(job, proc_handle):
                    a.close_handle(job)
                    job = 0
            except Exception:
                if job:
                    a.close_handle(job)
                job = 0
        _add_stage(stages, "spawn", t_stage)

        deadline = time.monotonic() + timeout
        last_new_at: float | None = None
        target_exe_name = target.executable.name.lower()
        root_exit_code: int | None = None
        root_exited_zero = False
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if owned:
                try:
                    if a.wait_process(proc_handle, 0) == int(getattr(a, "WAIT_OBJECT_0", 0)):
                        root_exit_code = a.get_process_exit_code(proc_handle)
                        if root_exit_code == 0:
                            root_exited_zero = True
                        elif not windows_out:
                            raise WMISError(
                                APPLICATION_LAUNCH_FAILED,
                                f"Application exited before creating a top-level window (pid={pid}, exit_code={root_exit_code}).",
                                details={"pid": pid, "exit_code": root_exit_code},
                            )
                except WMISError:
                    raise
                except Exception:
                    pass
            tree_pids: set[int] = {int(pid)}
            if owned:
                try:
                    tree_pids = {int(p) for p in a.get_process_tree_pids(pid)}
                except Exception:
                    tree_pids = {int(pid)}
            fallback_name = target_exe_name if root_exited_zero else ""
            for hwnd in a.enum_windows():
                hwnd_i = int(hwnd)
                if hwnd_i in baseline or hwnd_i in created_hwnds:
                    continue
                if not _is_launch_candidate(a, hwnd_i, tree_pids=tree_pids, owned=owned, fallback_exe_name=fallback_name):
                    continue
                created_hwnds.append(hwnd_i)
                last_new_at = time.monotonic()
                # The app ignored SW_HIDE and showed itself before we could place it:
                # record the physical-screen flash honestly, then hide it immediately.
                try:
                    if a.is_window_visible(hwnd_i):
                        flash_observed = True
                        a.show_window(hwnd_i, int(getattr(a, "SW_HIDE", 0)))
                except Exception:
                    pass
                t_place = clock()
                placed = None
                place_error: WindowMoveError | None = None
                for attempt in range(3):
                    try:
                        placed = place_new_window_on_display(hwnd_i, display, keep_hidden=True, api_mod=a)
                        break
                    except WindowMoveError as exc:
                        place_error = exc
                        if exc.reason != "place_failed" or attempt >= 2:
                            break
                        sleep(0.08)
                if placed is None:
                    _cleanup_failed_launch(a, owned=owned, job=job, proc_handle=proc_handle, hwnds=created_hwnds)
                    assert place_error is not None
                    raise WMISError(
                        VDD_UNAVAILABLE,
                        f"The launched window could not be placed on the virtual display: {place_error}",
                        details={"reason": place_error.reason, "hwnd": hwnd_i, "result": place_error.result},
                    ) from place_error
                _add_stage(stages, "place", t_place)
                t_show = clock()
                try:
                    a.show_window_no_activate(hwnd_i)
                except Exception as exc:  # noqa: BLE001
                    _cleanup_failed_launch(a, owned=owned, job=job, proc_handle=proc_handle, hwnds=created_hwnds)
                    raise WMISError(VDD_UNAVAILABLE, f"Could not show the launched window without activation: {exc}") from exc
                # Wait until the window is visible, not minimized and still on the VDD.
                shown = False
                show_deadline = time.monotonic() + 1.0
                while time.monotonic() < show_deadline:
                    try:
                        if a.is_window_visible(hwnd_i) and not a.is_iconic(hwnd_i) and _on_display(a, hwnd_i, display):
                            shown = True
                            break
                    except Exception:
                        pass
                    sleep(0.02)
                if not shown:
                    try:
                        if a.is_window_visible(hwnd_i) and not _on_display(a, hwnd_i, display):
                            # Some apps reposition themselves when shown; re-place once.
                            place_new_window_on_display(hwnd_i, display, keep_hidden=False, api_mod=a)
                            a.show_window_no_activate(hwnd_i)
                            end = time.monotonic() + 0.5
                            while time.monotonic() < end:
                                if a.is_window_visible(hwnd_i) and not a.is_iconic(hwnd_i) and _on_display(a, hwnd_i, display):
                                    shown = True
                                    break
                                sleep(0.02)
                    except Exception:
                        shown = False
                if not shown:
                    _cleanup_failed_launch(a, owned=owned, job=job, proc_handle=proc_handle, hwnds=created_hwnds)
                    raise WMISError(
                        VDD_UNAVAILABLE,
                        "The launched window did not become visible on the virtual desktop.",
                        details={"hwnd": hwnd_i, "display": display.get("device", "")},
                    )
                _add_stage(stages, "show", t_show)
                try:
                    win_pid = int(a.get_window_pid(hwnd_i))
                except Exception:
                    win_pid = int(pid)
                windows_out.append(
                    {
                        "hwnd": hwnd_i,
                        "window_id": f"win-{hwnd_i:x}",
                        "pid": win_pid,
                        "class_name": str(a.get_class_name(hwnd_i) or ""),
                        "title": str(a.get_window_text(hwnd_i) or ""),
                        "on_display": True,
                    }
                )
            if windows_out and last_new_at is not None and (time.monotonic() - last_new_at) >= STABLE_WINDOW_S:
                break
            sleep(POLL_INTERVAL_S)

        if not windows_out:
            if owned:
                try:
                    exited = root_exited_zero or a.wait_process(proc_handle, 0) == int(getattr(a, "WAIT_OBJECT_0", 0))
                except Exception:
                    exited = root_exited_zero
                if exited:
                    code = root_exit_code if root_exit_code is not None else a.get_process_exit_code(proc_handle)
                    raise WMISError(
                        APPLICATION_LAUNCH_FAILED,
                        f"Application exited before creating a top-level window (pid={pid}, exit_code={code}).",
                        details={"pid": pid, "exit_code": code},
                    )
            _cleanup_failed_launch(a, owned=owned, job=job, proc_handle=proc_handle, hwnds=created_hwnds)
            raise WMISError(
                TIMEOUT,
                f"No top-level window appeared on the virtual desktop within {timeout:.2f}s (pid={pid}).",
                details={"pid": pid, "timeout": timeout, "executable": str(target.executable)},
            )
        _add_stage(stages, "wait_window", t_stage)
        total_ms = round((clock() - t_total) * 1000.0, 1)
        totals = dict(stages)
        totals["total"] = total_ms
        launched_pids: set[int] = {int(pid)}
        if owned:
            try:
                launched_pids |= {int(p) for p in a.get_process_tree_pids(pid)}
            except Exception:
                pass
        for win in windows_out:
            launched_pids.add(int(win.get("pid") or 0))
        launched_pids.discard(0)
        limitations = [
            "posted key/mouse messages cannot reach DirectInput/Raw Input/game/anti-cheat apps",
        ]
        note = ""
        if flash_observed:
            note = "flash_observed=true: the app became visible on the physical desktop before it could be hidden and moved to the virtual display."
        return {
            "ok": True,
            "status": "launched",
            "method": "post_show_noactivate",
            "executable": str(target.executable),
            "pid": int(pid),
            "owned_process": owned,
            "is_folder": bool(target.is_folder),
            "windows": windows_out,
            "launched_pids": sorted(launched_pids),
            "flash_observed": bool(flash_observed),
            "stages": totals,
            "limitations": limitations,
            "note": note,
        }
    finally:
        if proc_handle:
            a.close_handle(proc_handle)
        if thread_handle:
            a.close_handle(thread_handle)
        if job:
            a.close_handle(job)


def _on_display(a: Any, hwnd: int, display: dict[str, Any]) -> bool:
    try:
        monitor = a.monitor_from_window(hwnd)
        if monitor and str(monitor.get("device", "")) == str(display.get("device", "")):
            return True
        rect = a.get_window_rect(hwnd)
        target = display.get("rect") or {}
        left = max(rect.left, int(target.get("left", 0)))
        top = max(rect.top, int(target.get("top", 0)))
        right = min(rect.right, int(target.get("right", 0)))
        bottom = min(rect.bottom, int(target.get("bottom", 0)))
        if right <= left or bottom <= top:
            return False
        win_area = max(1, rect.width() * rect.height())
        return ((right - left) * (bottom - top)) / float(win_area) >= 0.5
    except Exception:
        return False
