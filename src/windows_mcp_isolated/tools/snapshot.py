"""Screenshot and Snapshot tools backed by hidden-desktop capture + UIA."""

from __future__ import annotations

from typing import Any

from fastmcp.utilities.types import Image
from mcp.types import ToolAnnotations

from windows_mcp_isolated.compat.input_args import as_bool, as_int_list, as_region
from windows_mcp_isolated.compat.snapshot_format import (
    annotate_and_label,
    build_capture_text,
    save_screenshot,
)
from windows_mcp_isolated.controller.session import get_session
from windows_mcp_isolated.errors import UNSUPPORTED_INTERACTION, WMISError
from windows_mcp_isolated.tools._helpers import _summarize, ensure_and_request, parse_shared_target, parse_vdd_target, run_action


def register(mcp: Any) -> None:
    @mcp.tool(
        name="Screenshot",
        description=(
            "Captures a fast screenshot of the Route 1 隔离桌面 (hidden isolated desktop) using PrintWindow composition. "
            "Skips UI tree extraction for speed. Set display=[0] to select a display index; "
            "region=[left, top, right, bottom] crops the capture in hidden-desktop screen coordinates; "
            "save_path saves the PNG (existing files are never overwritten). "
            "target='vdd' captures the approved Route 3 虚拟桌面VDD (whole virtual display full-screen via WGC, including same-app popups/menus) requested via VirtualDesktop; "
            "target='shared:<share_id>' captures a Route 2 共享桌面 user-shared real-desktop window requested via ShareWindow "
            "(background observation only; works even when other windows cover it and never activates it; "
            "region/display/annotation do not apply). "
            "Use Snapshot when you need labelled interactive elements."
        ),
        annotations=ToolAnnotations(
            title="Screenshot",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def screenshot_tool(
        use_annotation: bool | str = False,
        width_reference_line: int | None = None,
        height_reference_line: int | None = None,
        display: list[int] | str | None = None,
        region: list[int] | str | None = None,
        save_path: str | None = None,
        target: str | None = None,
    ) -> list[Any]:
        session = get_session()

        def _do() -> list[Any]:
            annotate = as_bool(use_annotation, "use_annotation", False)
            display_list = as_int_list(display, "display")
            region_list = as_region(region)
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                if annotate or display_list is not None or region_list is not None or width_reference_line or height_reference_line:
                    raise ValueError("Virtual desktop screenshots do not support annotation, display, region or reference lines; use Snapshot(target='vdd') to annotate.")
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                result = session.virtual_desktop.screenshot(sid)
                text = result["text"]
                if save_path:
                    saved = save_screenshot(result["data"], save_path)
                    text += f"\nScreenshot Saved To: {saved}"
                session.notify_state()
                return [text, Image(data=result["data"], format="png")]
            share_id = parse_shared_target(target)
            if share_id is not None:
                if annotate or display_list is not None or region_list is not None or width_reference_line or height_reference_line:
                    raise ValueError("Shared target screenshots do not support annotation, display, region or reference lines; use Snapshot(target=...) to annotate.")
                result = session.shared.screenshot(share_id)
                text = result["text"]
                if save_path:
                    saved = save_screenshot(result["data"], save_path)
                    text += f"\nScreenshot Saved To: {saved}"
                session.notify_state()
                return [text, Image(data=result["data"], format="png")]
            session.ensure_started()
            capture = session.capture_frame(
                scale=session.settings.screenshot_scale,
                region=region_list,
                display=display_list,
                max_image_size=session.settings.max_image_size,
            )
            meta = capture["meta"]
            png_bytes = capture["data"]
            uia_state: dict[str, Any] = {}
            if annotate:
                uia_state = session.request(
                    "uia.snapshot",
                    {"include_tree": True, "max_nodes": 300, "timeout_ms": min(10000, int(session.settings.uia_timeout * 1000))},
                    mutating=False,
                    timeout=min(12.0, session.settings.uia_timeout + 2),
                )
            if annotate or (width_reference_line and width_reference_line > 0) or (height_reference_line and height_reference_line > 0):
                png_bytes, _labels, _ = annotate_and_label(
                    png_bytes=png_bytes,
                    meta=meta,
                    uia_state=uia_state,
                    use_annotation=annotate,
                    width_reference_line=width_reference_line,
                    height_reference_line=height_reference_line,
                    region=region_list,
                )
            saved = save_screenshot(png_bytes, save_path) if save_path else None
            session.set_latest_frame(meta, png_bytes)
            text = build_capture_text(
                meta=meta,
                saved_path=saved,
                note="UI Tree: Skipped for fast screenshot-only capture. Call Snapshot when you need labelled elements.",
            )
            return [text, Image(data=png_bytes, format="png")]

        return run_action("Screenshot", f"annotation={use_annotation}, region={region}, target={target}", _do, session=session)

    @mcp.tool(
        name="Snapshot",
        description=(
            "Captures the hidden AI desktop and returns an annotated screenshot plus labelled interactive "
            "elements from the UI Automation tree. Set use_annotation=False for a clean screenshot. "
            "Set use_ui_tree=False for a faster screenshot-only snapshot. Set display=[0] or "
            "region=[left, top, right, bottom] to limit capture. Set save_path to also save the PNG "
            "(existing files are never overwritten). Use label ids from the output with Click/Type/Scroll. "
            "Set use_dom=True for a worker-launched browser with CDP attached to list page DOM elements instead of "
            "UIA. Hidden-desktop limitations: GPU/Canvas, some WPF and Store/UWP apps may not render or expose UIA. "
            "target='vdd' snapshots the approved Route 3 虚拟桌面VDD (full virtual-display frame + merged read-only UIA of all allowed windows on that display); "
            "target='shared:<share_id>' snapshots a Route 2 共享桌面 shared real-desktop window (PrintWindow + read-only UIA, "
            "client-area elements; works even when other windows cover it). Labels are used with Click/Type/Scroll "
            "using the same target."
        ),
        annotations=ToolAnnotations(
            title="Snapshot",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def snapshot_tool(
        use_vision: bool | str = False,
        use_dom: bool | str = False,
        use_annotation: bool | str = True,
        use_ui_tree: bool | str = True,
        width_reference_line: int | None = None,
        height_reference_line: int | None = None,
        display: list[int] | str | None = None,
        region: list[int] | str | None = None,
        save_path: str | None = None,
        target: str | None = None,
    ) -> list[Any]:
        session = get_session()

        def _do() -> list[Any]:
            annotate = as_bool(use_annotation, "use_annotation", True)
            ui_tree = as_bool(use_ui_tree, "use_ui_tree", True)
            dom = as_bool(use_dom, "use_dom", False)
            as_bool(use_vision, "use_vision", False)  # validate type only
            display_list = as_int_list(display, "display")
            region_list = as_region(region)
            vdd_target = parse_vdd_target(target)
            if vdd_target is not None:
                if dom or display_list is not None or region_list is not None:
                    raise ValueError("Virtual desktop snapshots do not support use_dom, display or region.")
                sid = session.virtual_desktop.resolve_session_id(vdd_target or None)
                result = session.virtual_desktop.snapshot(sid, use_annotation=annotate and ui_tree)
                text = result["text"]
                if save_path:
                    saved = save_screenshot(result["data"], save_path)
                    text += f"\nScreenshot Saved To: {saved}"
                session.notify_state()
                return [text, Image(data=result["data"], format="png")]
            share_id = parse_shared_target(target)
            if share_id is not None:
                if dom or display_list is not None or region_list is not None:
                    raise ValueError("Shared target snapshots do not support use_dom, display or region.")
                result = session.shared.snapshot(share_id, use_annotation=annotate and ui_tree)
                text = result["text"]
                if save_path:
                    saved = save_screenshot(result["data"], save_path)
                    text += f"\nScreenshot Saved To: {saved}"
                session.notify_state()
                return [text, Image(data=result["data"], format="png")]
            session.ensure_started()
            capture = session.capture_frame(
                scale=session.settings.screenshot_scale,
                region=region_list,
                display=display_list,
                max_image_size=session.settings.max_image_size,
            )
            meta = capture["meta"]
            png_bytes = capture["data"]
            if ui_tree:
                uia_state = session.request(
                    "uia.snapshot",
                    {
                        "include_tree": True,
                        "max_nodes": 600,
                        "timeout_ms": int(session.settings.uia_timeout * 1000),
                        "use_dom": dom,
                    },
                    mutating=False,
                    timeout=session.settings.uia_timeout + 5,
                )
            else:
                uia_state = {}
            png_out, labels, summary = annotate_and_label(
                png_bytes=png_bytes,
                meta=meta,
                uia_state=uia_state,
                use_annotation=annotate,
                width_reference_line=width_reference_line,
                height_reference_line=height_reference_line,
                region=region_list,
            )
            if ui_tree:
                session.snapshot_cache.replace(labels)
            else:
                session.snapshot_cache.clear()
                summary += "\nUI Tree: Skipped for fast screenshot-only capture. Call Snapshot when you need labelled elements."
            saved = save_screenshot(png_out, save_path) if save_path else None
            if saved:
                summary += f"\nScreenshot Saved To: {saved}"
            session.set_latest_frame(meta, png_out)
            return [summary, Image(data=png_out, format="png")]

        return run_action(
            "Snapshot",
            f"annotation={use_annotation}, ui_tree={use_ui_tree}, region={region}, target={target}",
            _do,
            session=session,
        )
