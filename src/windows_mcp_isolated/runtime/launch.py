"""Application launching inside the hidden desktop.

We deliberately avoid ShellExecute / Start Menu activation because packaged
(UWP/Store) apps activated through the shell can open on the user's default
desktop. Only classic executables are launched, directly with CreateProcessW.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import winreg

from windows_mcp_isolated.errors import (
    APPLICATION_LAUNCH_FAILED,
    UNSUPPORTED_APPLICATION,
    WMISError,
)
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.runtime.windows import WindowRecord, WindowRegistry

BROWSER_EXECUTABLES = {"chrome.exe", "msedge.exe", "brave.exe", "chromium.exe", "vivaldi.exe"}


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return value


def _lookup_app_paths(name: str) -> str | None:
    candidates = [name]
    if not name.lower().endswith(".exe"):
        candidates.append(name + ".exe")
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for candidate in candidates:
            subkey = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{candidate}"
            try:
                with winreg.OpenKey(root, subkey) as key:
                    value, _ = winreg.QueryValueEx(key, "")
                    path = _strip_quotes(str(value))
                    if path and Path(path).is_file():
                        return path
            except OSError:
                continue
    return None


def resolve_launch_name(name: str) -> Path:
    raw = _strip_quotes(name)
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    found = None
    if os.sep not in raw and "/" not in raw:
        found = _lookup_app_paths(raw)
    if found:
        return Path(found).resolve()
    import shutil

    which = shutil.which(raw)
    if which and Path(which).is_file():
        return Path(which).resolve()
    # PATH lookup may need .exe suffix when given a bare name.
    if "." not in raw:
        which = shutil.which(raw + ".exe")
        if which and Path(which).is_file():
            return Path(which).resolve()
    raise WMISError(
        UNSUPPORTED_APPLICATION,
        f"Application '{name}' could not be resolved to a classic executable.",
        hint="Use App(mode='launch_executable', executable=<absolute .exe path>) for classic Win32 applications.",
    )


def resolve_executable(executable: str) -> Path:
    raw = _strip_quotes(executable)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise WMISError(
            UNSUPPORTED_APPLICATION,
            f"launch_executable requires an absolute executable path: {executable}",
        )
    if not path.is_file():
        raise WMISError(UNSUPPORTED_APPLICATION, f"Executable does not exist: {path}")
    return path.resolve()


def reject_unsupported_executable(path: Path) -> None:
    lower = str(path).lower()
    name = path.name.lower()
    local_apps = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps").lower()
    if "\\windowsapps\\" in lower or (local_apps and lower.startswith(local_apps + "\\")):
        raise WMISError(
            UNSUPPORTED_APPLICATION,
            f"Packaged/Store application is not supported in the hidden desktop: {path}",
            hint="Packaged apps may open on the user's default desktop; launch only classic Win32 .exe files.",
        )
    if name in {"explorer.exe"}:
        raise WMISError(
            UNSUPPORTED_APPLICATION,
            "Launching explorer.exe / shell activation is not supported in the hidden desktop.",
            hint="Open classic application executables directly.",
        )
    try:
        attrs = api.kernel32.GetFileAttributesW(str(path))
        if attrs != 0xFFFFFFFF and (attrs & 0x400):  # FILE_ATTRIBUTE_REPARSE_POINT
            raise WMISError(
                UNSUPPORTED_APPLICATION,
                f"Refusing to launch reparse point / app execution alias: {path}",
            )
    except WMISError:
        raise
    except Exception:
        pass


def _quote_arg(arg: str) -> str:
    if not arg:
        return '""'
    if not re.search(r'[\s"]', arg):
        return arg
    return '"' + arg.replace('"', '\\"') + '"'


def _build_command_line(parts: list[str]) -> str:
    return " ".join(_quote_arg(part) for part in parts)


def _append_browser_args(executable: Path, args: list[str], *, runtime_dir: Path, session_id: str, browser_cdp: str) -> tuple[list[str], Path | None]:
    if executable.name.lower() not in BROWSER_EXECUTABLES or browser_cdp == "off":
        return args, None
    # Fixed persistent profile per browser: cookies, login state, history, extensions and
    # saved-password autofill survive across isolated desktop sessions, like a normal
    # browser on this machine (still separate from the user's real Edge/Chrome profile).
    _ = session_id
    profile = runtime_dir / "profiles" / f"persistent-{executable.stem.lower()}"
    profile.mkdir(parents=True, exist_ok=True)
    extra = [
        f"--user-data-dir={profile}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling",
        "--disable-features=CalculateNativeWinOcclusion",
        "--disable-sync",
    ]
    merged = extra + list(args)
    # Chrome needs a URL; about:blank if caller gave no positional argument.
    if not any(not a.startswith("-") for a in args):
        merged.append("about:blank")
    return merged, profile


def _wait_for_window(
    registry: WindowRegistry,
    process_handle: int,
    pid: int,
    timeout: float,
) -> list[WindowRecord]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tree_pids = api.get_process_tree_pids(pid)
        matches = [w for w in registry.list_windows() if w.pid in tree_pids]
        if matches:
            return matches
        wait_state = api.wait_process(process_handle, 100)
        if wait_state == api.WAIT_OBJECT_0:
            # One last scan in case a descendant created the window before exit.
            tree_pids = api.get_process_tree_pids(pid)
            matches = [w for w in registry.list_windows() if w.pid in tree_pids]
            if matches:
                return matches
            code = api.get_process_exit_code(process_handle)
            raise WMISError(
                APPLICATION_LAUNCH_FAILED,
                f"Application exited before creating a window in the hidden desktop (pid={pid}, exit_code={code}).",
                details={"pid": pid, "exit_code": code},
            )
    raise WMISError(
        APPLICATION_LAUNCH_FAILED,
        f"Application did not create a window in the hidden desktop within {timeout:.1f}s (pid={pid}).",
        details={"pid": pid},
        hint="The app may be single-instance, packaged, or require the interactive shell; it was not adopted from the user's desktop.",
    )


def launch_application(
    *,
    mode: str,
    registry: WindowRegistry,
    desktop_name: str,
    runtime_dir: Path,
    session_id: str,
    browser_cdp: str,
    timeout: float,
    name: str | None = None,
    executable: str | None = None,
    args: list[str] | str | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    if mode == "launch":
        if not name:
            raise ValueError('name is required for mode="launch"')
        if any(value is not None for value in (executable, args, cwd)):
            raise ValueError('executable, args, and cwd require mode="launch_executable"')
        exe_path = resolve_launch_name(name)
        launch_args: list[str] = []
        launch_cwd = None
    elif mode == "launch_executable":
        if executable is None:
            raise ValueError('executable is required for mode="launch_executable"')
        if name is not None:
            raise ValueError('name is not supported for mode="launch_executable"')
        exe_path = resolve_executable(executable)
        if args is None:
            launch_args = []
        elif isinstance(args, list):
            if not all(isinstance(a, str) for a in args):
                raise ValueError("args must be a list of strings")
            launch_args = args
        elif isinstance(args, str):
            import json

            parsed = json.loads(args)
            if not isinstance(parsed, list) or not all(isinstance(a, str) for a in parsed):
                raise ValueError("args must be a list of strings")
            launch_args = parsed
        else:
            raise ValueError("args must be a list of strings")
        if cwd is not None:
            cwd_path = Path(cwd).expanduser().resolve()
            if not cwd_path.is_dir():
                raise ValueError(f"Working directory does not exist: {cwd_path}")
            launch_cwd = str(cwd_path)
        else:
            launch_cwd = None
    else:
        raise ValueError(f"Unsupported launch mode: {mode}")

    reject_unsupported_executable(exe_path)
    launch_args, profile_path = _append_browser_args(
        exe_path,
        launch_args,
        runtime_dir=runtime_dir,
        session_id=session_id,
        browser_cdp=browser_cdp,
    )
    command_line = _build_command_line([str(exe_path), *launch_args])
    proc_handle = thread_handle = 0
    try:
        proc_handle, thread_handle, pid, _tid = api.create_process(
            command_line,
            cwd=launch_cwd,
            env=None,  # inherit worker's already-minimal environment
            desktop=desktop_name,
            flags=api.CREATE_NO_WINDOW | api.CREATE_UNICODE_ENVIRONMENT,
            show_hidden=False,
        )
        api.close_handle(thread_handle)
        thread_handle = 0
        windows = _wait_for_window(registry, proc_handle, pid, timeout)
        return {
            "pid": pid,
            "executable": str(exe_path),
            "args": launch_args,
            "cwd": launch_cwd,
            "browser": profile_path is not None,
            "profile": str(profile_path) if profile_path is not None else None,
            "windows": [w.to_dict() for w in windows],
        }
    except WMISError:
        if proc_handle:
            api.terminate_process(proc_handle)
        raise
    except Exception as exc:
        if proc_handle:
            api.terminate_process(proc_handle)
        if isinstance(exc, OSError):
            raise WMISError(APPLICATION_LAUNCH_FAILED, f"Failed to launch application: {exc}") from exc
        raise
    finally:
        if proc_handle:
            api.close_handle(proc_handle)
