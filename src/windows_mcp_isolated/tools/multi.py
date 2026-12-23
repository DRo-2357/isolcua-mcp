"""MultiSelect and MultiEdit tools."""

from __future__ import annotations

import json
from typing import Any

from mcp.types import ToolAnnotations

from windows_mcp_isolated.compat.input_args import as_bool
from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import WMISError
from windows_mcp_isolated.tools._helpers import ensure_and_request, run_action


def _as_list(value: Any, name: str) -> list[Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    return value


def register(mcp: Any) -> None:
    @mcp.tool(
        name="MultiSelect",
        description=(
            "Selects multiple items in the hidden AI desktop at coordinates locs=[[x,y], ...] or Snapshot "
            "labels=labels. Clicks are performed sequentially; press_ctrl is accepted for compatibility, "
            "but posted window messages cannot hold a global Ctrl modifier (a note is returned when used)."
        ),
        annotations=ToolAnnotations(
            title="MultiSelect",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def multi_select_tool(
        locs: list[list[int]] | str | None = None,
        labels: list[int] | str | None = None,
        press_ctrl: bool | str = True,
    ) -> str:
        session = get_session()

        def _do() -> str:
            parsed_locs = _as_list(locs, "locs") or []
            parsed_labels = _as_list(labels, "labels")
            press = as_bool(press_ctrl, "press_ctrl", True)
            if locs is None and labels is None:
                raise ValueError("Either locs or labels must be provided.")
            targets: list[tuple[list[int], str | None]] = []
            for item in parsed_locs:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise ValueError(f"Each loc item must be [x, y]. Invalid: {item!r}")
                targets.append(([int(item[0]), int(item[1])], None))
            if parsed_labels is not None:
                if not isinstance(parsed_labels, list):
                    raise ValueError("labels must be a list of label ids")
                for label in parsed_labels:
                    entry = session.snapshot_cache.resolve(int(label))
                    targets.append(([int(entry["x"]), int(entry["y"])], entry.get("node_id")))
            if not targets:
                raise ValueError("No locations or labels to select.")
            session.ensure_started()
            for point, element_id in targets:
                params: dict[str, Any] = {"x": point[0], "y": point[1], "button": "left", "clicks": 1}
                if element_id:
                    params["element_id"] = element_id
                session.request("input.click", params, mutating=True)
            elements = "\n".join(f"({point[0]},{point[1]})" for point, _ in targets)
            result = f"Multi-selected elements at:\n{elements}"
            if press and len(targets) > 1:
                result += "\nNote: Ctrl-modifier multi-selection is not applied by posted messages; elements were clicked sequentially."
            return result

        return run_action("MultiSelect", f"locs={locs}, labels={labels}, press_ctrl={press_ctrl}", _do, session=session)

    @mcp.tool(
        name="MultiEdit",
        description=(
            "Enters text into multiple input fields in the hidden AI desktop at coordinates "
            "locs=[[x,y,text], ...] or Snapshot labels=[[label,text], ...]. Provide either locs or labels. "
            "Each field is verified individually; if a step fails the error reports how many steps completed."
        ),
        annotations=ToolAnnotations(
            title="MultiEdit",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def multi_edit_tool(
        locs: list[list[Any]] | str | None = None,
        labels: list[list[Any]] | str | None = None,
    ) -> str:
        session = get_session()

        def _do() -> str:
            parsed_locs = _as_list(locs, "locs") or []
            parsed_labels = _as_list(labels, "labels")
            if locs is None and labels is None:
                raise ValueError("Either locs or labels must be provided.")
            targets: list[tuple[list[int], str, str | None]] = []
            for item in parsed_locs:
                if not isinstance(item, (list, tuple)) or len(item) != 3:
                    raise ValueError(f"Each loc item must be [x, y, text]. Invalid: {item!r}")
                targets.append(([int(item[0]), int(item[1])], str(item[2]), None))
            if parsed_labels is not None:
                if not isinstance(parsed_labels, list):
                    raise ValueError("labels must be a list of [label, text] pairs")
                for item in parsed_labels:
                    if not isinstance(item, (list, tuple)) or len(item) != 2:
                        raise ValueError(f"Each label item must be [label, text]. Invalid: {item!r}")
                    entry = session.snapshot_cache.resolve(int(item[0]))
                    targets.append(([int(entry["x"]), int(entry["y"])], str(item[1]), entry.get("node_id")))
            if not targets:
                raise ValueError("No locations or labels to edit.")
            session.ensure_started()
            completed = 0
            for point, text, element_id in targets:
                params: dict[str, Any] = {
                    "x": point[0],
                    "y": point[1],
                    "text": text,
                    "clear": False,
                    "caret_position": "end",
                    "press_enter": False,
                }
                if element_id:
                    params["element_id"] = element_id
                try:
                    session.request("input.type", params, mutating=True)
                except WMISError as exc:
                    raise WMISError(
                        exc.code,
                        f"{exc.message} (completed {completed}/{len(targets)} fields)",
                        details=exc.details,
                        retryable=exc.retryable,
                    ) from exc
                completed += 1
            summary = ", ".join(f"({point[0]},{point[1]}) with text '{text}'" for point, text, _ in targets)
            return f"Multi-edited elements at: {summary}"

        return run_action("MultiEdit", f"locs={locs}, labels={labels}", _do, session=session)
