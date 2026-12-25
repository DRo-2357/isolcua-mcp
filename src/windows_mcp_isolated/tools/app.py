"""App tool: launch and manage applications in the hidden desktop."""

from __future__ import annotations

import json
from typing import Any, Literal

from mcp.types import ToolAnnotations

from windows_mcp_isolated.compat.input_args import as_int_list
from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import WINDOW_NOT_FOUND, WMISError
from windows_mcp_isolated.tools._helpers import ensure_and_request, run_action


def _as_args(value: list[str] | str | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        if not all(isinstance(item, str) for item in value):
            raise ValueError("args must be a list of strings")
        return value
    parsed = json.loads(value)
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError("args must be a list of strings")
    return parsed


def register(mcp: Any) -> None:
    @mcp.tool(
        name="App",
        description=(
            "Open/start/launch applications and manage windows inside the Route 1 隔离桌面 (hidden isolated desktop). "
            "Modes: 'launch' (resolve a classic executable by name/path; packaged Store/UWP apps are rejected), "
            "'launch_executable' (strict absolute .exe path + args + optional cwd), "
            "'resize' (resize a matching hidden-desktop window), 'switch' (restore if minimized, then raise and "
            "focus a matching window in the hidden desktop; select by name or Snapshot window_id). Applications "
            "started here run in the hidden "
            "desktop; ShellExecute/Start Menu activation is never used."
        ),
        annotations=ToolAnnotations(
            title="App",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def app_tool(
        mode: Literal["launch", "launch_executable", "resize", "switch"] = "launch",
        name: str | None = None,
        window_id: int | None = None,
        window_loc: list[int] | str | None = None,
        window_size: list[int] | str | None = None,
        executable: str | None = None,
        args: list[str] | str | None = None,
        cwd: str | None = None,
    ) -> str:
        session = get_session()

        def _do() -> str:
            if mode == "launch_executable":
                if executable is None:
                    raise ValueError('executable is required for mode="launch_executable"')
                if any(value is not None for value in (name, window_id, window_loc, window_size)):
                    raise ValueError('name, window_id, window_loc, and window_size are not supported for mode="launch_executable"')
                parsed_args = _as_args(args)
                session.ensure_started()
                result = session.request(
                    "app.launch",
                    {
                        "mode": "launch_executable",
                        "executable": executable,
                        "args": parsed_args,
                        "cwd": cwd,
                        "timeout": session.settings.launch_timeout,
                    },
                    mutating=True,
                    timeout=session.settings.launch_timeout + 5,
                )
                return json.dumps(result, ensure_ascii=False, indent=2)

            if mode == "launch":
                if not name:
                    raise ValueError('name is required for mode="launch"')
                if any(value is not None for value in (executable, args, cwd, window_id, window_loc, window_size)):
                    raise ValueError('executable, args, cwd, window_id, window_loc, and window_size require launch modes')
                session.ensure_started()
                result = session.request(
                    "app.launch",
                    {"mode": "launch", "name": name, "timeout": session.settings.launch_timeout},
                    mutating=True,
                    timeout=session.settings.launch_timeout + 5,
                )
                return json.dumps(result, ensure_ascii=False, indent=2)

            if mode not in {"resize", "switch"}:
                raise ValueError(f"Unsupported App mode: {mode!r}")
            if any(value is not None for value in (executable, args, cwd)):
                raise ValueError('executable, args, and cwd require mode="launch_executable"')
            if window_id is not None and name:
                raise ValueError("Provide either name or window_id, not both")
            loc = as_int_list(window_loc, "window_loc")
            size = as_int_list(window_size, "window_size")
            if loc is not None and len(loc) != 2:
                raise ValueError("window_loc must be [x, y]")
            if size is not None and len(size) != 2:
                raise ValueError("window_size must be [width, height]")
            windows = ensure_and_request(session, "windows.list", {}, mutating=False)
            if window_id is not None:
                try:
                    wanted_id = int(window_id)
                except Exception as exc:
                    raise ValueError("window_id must be an integer") from exc
                matched = [w for w in windows if int(w.get("window_id") or 0) == wanted_id]
                if not matched:
                    raise WMISError(
                        WINDOW_NOT_FOUND,
                        f"No hidden-desktop window has window_id={wanted_id}.",
                        hint="Use Snapshot to inspect opened windows and their [id=N] values.",
                    )
                if mode == "resize" and matched[0].get("minimized"):
                    raise WMISError(
                        WINDOW_NOT_FOUND,
                        f"Window {wanted_id} is minimized; switch to it first before resizing.",
                    )
                candidates = matched
            else:
                active = [w for w in windows if not w.get("minimized")]
                minimized = [w for w in windows if w.get("minimized")]
                candidates = active if mode == "resize" else (active + minimized)
                if name:
                    needle = name.lower()
                    candidates = [
                        w
                        for w in candidates
                        if needle in str(w.get("title", "")).lower()
                        or needle in str(w.get("class_name", "")).lower()
                        or needle in str(w.get("process_name", "")).lower()
                    ]
            if not candidates:
                raise WMISError(
                    WINDOW_NOT_FOUND,
                    f"No hidden-desktop window matched {name or window_id!r}.",
                    hint="Use Snapshot to inspect opened windows in the hidden desktop.",
                )
            window = candidates[0]
            params = {"mode": mode, "window_id": window["window_id"]}
            if loc is not None:
                params["window_loc"] = loc
            if size is not None:
                params["window_size"] = size
            result = ensure_and_request(session, "app.control", params, mutating=True)
            return json.dumps(result, ensure_ascii=False, indent=2)

        return run_action(
            "App",
            f"mode={mode}, name={name}, executable={executable}",
            _do,
            session=session,
        )
