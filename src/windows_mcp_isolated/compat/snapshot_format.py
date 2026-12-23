"""Snapshot labelling, annotation, text response, and save_path helpers.

Adapted from CursorTouch/Windows-MCP 0.9.1 (MIT).
Copyright (c) 2025 JEOMON GEORGE. See third_party/windows-mcp/LICENSE.md.

The response layout and save_path rules follow Windows-MCP 0.9.1
(tools/_snapshot_helpers.py and desktop/screenshot_file.py, MIT) but operate
on hidden-desktop capture/UIA data with no dependency on the installed
windows_mcp package.
"""

from __future__ import annotations

import io
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from windows_mcp_isolated.compat.input_args import as_region
from windows_mcp_isolated.errors import WMISError

_PRIVATE_USE_RE = re.compile(r"[\ue000-\uf8ff\U000f0000-\U0010ffff]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def repair_surrogates(text: str) -> str:
    if not _SURROGATE_RE.search(text):
        return text
    out: list[str] = []
    i = 0
    end = len(text)
    while i < end:
        code = ord(text[i])
        if 0xD800 <= code <= 0xDBFF and i + 1 < end:
            low = ord(text[i + 1])
            if 0xDC00 <= low <= 0xDFFF:
                out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                i += 2
                continue
        if 0xD800 <= code <= 0xDFFF:
            out.append("\ufffd")
        else:
            out.append(text[i])
        i += 1
    return "".join(out)


def remove_private_use_chars(text: str) -> str:
    return _PRIVATE_USE_RE.sub("", text)


def clean_text(value: Any) -> Any:
    if isinstance(value, str):
        return remove_private_use_chars(repair_surrogates(value))
    if isinstance(value, dict):
        return {clean_text(k): clean_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_text(v) for v in value]
    return value


def save_screenshot(screenshot_bytes: bytes | None, save_path: str) -> str:
    if not screenshot_bytes:
        raise ValueError("No screenshot was captured, so nothing could be saved.")
    raw = save_path.strip()
    if not raw:
        raise ValueError("save_path must not be empty.")
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not path.is_absolute():
        raise ValueError(f"save_path must be an absolute path, got {save_path!r}.")
    if path.is_dir() or raw.endswith(("/", "\\")):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = path / f"screenshot-{stamp}.png"
    elif path.suffix.lower() != ".png":
        path = path.with_name(path.name + ".png")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as file:
        file.write(screenshot_bytes)
    return str(path.resolve())


def _load_font() -> ImageFont.ImageFont:
    for name in ("segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, 14)
        except Exception:
            continue
    return ImageFont.load_default()


def _draw_label(draw: ImageDraw.ImageDraw, box: tuple[float, float, float, float], label: int, color: tuple[int, int, int], font: Any) -> None:
    left, top, right, bottom = box
    draw.rectangle([left, top, right, bottom], outline=color, width=2)
    text = str(label)
    text_box = draw.textbbox((0, 0), text, font=font)
    tw = text_box[2] - text_box[0]
    th = text_box[3] - text_box[1]
    tx = max(0, min(left, right - tw - 4))
    ty = max(0, top - th - 4)
    draw.rectangle([tx, ty, tx + tw + 4, ty + th + 4], fill=color)
    draw.text((tx + 2, ty + 2), text, fill=(255, 255, 255), font=font)


def annotate_and_label(
    *,
    png_bytes: bytes,
    meta: dict[str, Any],
    uia_state: dict[str, Any],
    use_annotation: bool = True,
    width_reference_line: int | None = None,
    height_reference_line: int | None = None,
    region: list[int] | None = None,
) -> tuple[bytes, dict[int, dict[str, Any]], str]:
    """Draw labelled boxes and build the text description.

    Returns (annotated_png, labels, ui_tree_text). Labels map id -> target info
    containing center x/y and element node_id.
    """
    scale = float(meta.get("scale") or 1.0)
    origin_x = int(meta.get("origin_x") or 0)
    origin_y = int(meta.get("origin_y") or 0)
    capture_w = int(meta.get("capture_width") or meta.get("width") or 0)
    capture_h = int(meta.get("capture_height") or meta.get("height") or 0)
    bounds = (origin_x, origin_y, origin_x + capture_w, origin_y + capture_h)

    elements = list(uia_state.get("elements") or [])
    scrollables = list(uia_state.get("scrollables") or [])
    texts = list(uia_state.get("texts") or [])

    def _in_scope(element: dict[str, Any]) -> bool:
        rect = element.get("rect")
        if not rect:
            return False
        if rect["right"] <= bounds[0] or rect["left"] >= bounds[2] or rect["bottom"] <= bounds[1] or rect["top"] >= bounds[3]:
            return False
        return True

    elements = [e for e in elements if _in_scope(e)]
    scrollables = [s for s in scrollables if _in_scope(s)]

    # Assign labels to interactive elements, plus scrollables that are not duplicates.
    labelled: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    for element in elements:
        node_id = str(element.get("node_id") or "")
        if node_id in seen_nodes:
            continue
        seen_nodes.add(node_id)
        labelled.append(element)
    for element in scrollables:
        node_id = str(element.get("node_id") or "")
        if node_id in seen_nodes:
            continue
        seen_nodes.add(node_id)
        labelled.append(element)

    labels: dict[int, dict[str, Any]] = {}
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    draw = ImageDraw.Draw(img)
    font = _load_font()
    palette = [
        (230, 25, 75),
        (60, 180, 75),
        (0, 130, 200),
        (245, 130, 48),
        (145, 30, 180),
        (70, 240, 240),
        (240, 50, 230),
        (210, 245, 60),
    ]

    # Grid reference lines (image pixel coordinates).
    if width_reference_line and width_reference_line > 0:
        step = int(width_reference_line)
        for x in range(0, img.width, step):
            draw.line([(x, 0), (x, img.height)], fill=(80, 80, 80), width=1)
            draw.text((x + 2, 2), str(x), fill=(200, 200, 200), font=font)
    if height_reference_line and height_reference_line > 0:
        step = int(height_reference_line)
        for y in range(0, img.height, step):
            draw.line([(0, y), (img.width, y)], fill=(80, 80, 80), width=1)
            draw.text((2, y + 2), str(y), fill=(200, 200, 200), font=font)

    for index, element in enumerate(labelled, start=1):
        rect = element["rect"]
        img_box = (
            (rect["left"] - origin_x) * scale,
            (rect["top"] - origin_y) * scale,
            (rect["right"] - origin_x) * scale,
            (rect["bottom"] - origin_y) * scale,
        )
        center = element.get("center") or [
            rect["left"] + rect["width"] // 2,
            rect["top"] + rect["height"] // 2,
        ]
        labels[index] = {
            "label": index,
            "node_id": element.get("node_id"),
            "window_id": element.get("window_id"),
            "window_name": element.get("window_name"),
            "name": element.get("name"),
            "control_type": element.get("control_type"),
            "x": int(center[0]),
            "y": int(center[1]),
            "rect": rect,
            "enabled": element.get("enabled"),
            "scrollable": element.get("scrollable"),
        }
        if use_annotation:
            _draw_label(draw, img_box, index, palette[(index - 1) % len(palette)], font)

    out = io.BytesIO()
    img.save(out, format="PNG")
    annotated_png = out.getvalue() if use_annotation or width_reference_line or height_reference_line else png_bytes

    # Build text description.
    lines: list[str] = []
    lines.append(f"Hidden Desktop: {meta.get('windows') and 'isolated Win32 desktop' or 'isolated Win32 desktop'}")
    lines.append(f"Screenshot Size: {img.width}x{img.height} (captured {capture_w}x{capture_h})")
    if scale < 0.999:
        coord_scale = round(1.0 / scale, 6)
        lines.append(
            f"Screenshot Coordinate Scale: {coord_scale} — image pixels are downscaled; multiply image pixel "
            f"coordinates by {coord_scale}, then add origin ({origin_x},{origin_y}) before passing to Click, "
            f"Move, Scroll, or any loc= argument."
        )
    else:
        lines.append(f"Screenshot Origin: ({origin_x},{origin_y}) — image pixel (0, 0) is screen coordinate ({origin_x},{origin_y}).")
    windows = meta.get("windows") or []
    if windows:
        lines.append("")
        lines.append("Opened Windows (hidden desktop):")
        for w in windows:
            lines.append(
                f"- [id={w.get('window_id')}] title={w.get('title')!r} class={w.get('class_name')!r} "
                f"pid={w.get('pid')} rect={w.get('rect')} minimized={w.get('minimized')}"
            )
    else:
        lines.append("Opened Windows: (none)")
    failed = meta.get("failed_windows") or []
    if failed:
        lines.append(f"Capture warnings (failed windows): {failed}")

    if labelled:
        lines.append("")
        lines.append("Interactive / Scrollable Elements (label -> target):")
        for index, element in enumerate(labelled, start=1):
            rect = element["rect"]
            center = element.get("center") or [rect["left"] + rect["width"] // 2, rect["top"] + rect["height"] // 2]
            extra = f" value={element.get('value')!r}" if element.get("value") else ""
            scroll = f" scrollable={element.get('scrollable')}" if element.get("scrollable") else ""
            lines.append(
                f"[{index}] {element.get('control_type')} name={element.get('name')!r} "
                f"window={element.get('window_name')!r} center=({center[0]},{center[1]}) "
                f"rect=({rect['left']},{rect['top']},{rect['right']},{rect['bottom']}) "
                f"enabled={element.get('enabled')}{extra}{scroll}"
            )
    else:
        lines.append("")
        lines.append("Interactive / Scrollable Elements: (none found)")

    if texts:
        unique_texts = []
        seen_text = set()
        for item in texts:
            value = item.get("text")
            if value and value not in seen_text:
                seen_text.add(value)
                unique_texts.append(value)
        if unique_texts:
            lines.append("")
            lines.append("Text Summary: " + " | ".join(unique_texts[:60]))

    notes: list[str] = []
    if uia_state.get("truncated"):
        notes.append("UI tree was truncated by the node budget; call Snapshot again or narrow scope.")
    if uia_state.get("timed_out"):
        notes.append("UI tree collection timed out; results may be incomplete.")
    if uia_state.get("failed_windows"):
        notes.append(f"UIA failed for windows: {uia_state.get('failed_windows')}")
    if notes:
        lines.append("")
        lines.append("Notes: " + " ".join(notes))

    return annotated_png, labels, "\n".join(lines)


def build_capture_text(
    *,
    meta: dict[str, Any],
    saved_path: str | None = None,
    note: str | None = None,
) -> str:
    lines = [
        "Hidden Desktop Screenshot (PrintWindow composition)",
        f"Screenshot Size: {meta.get('width')}x{meta.get('height')} "
        f"(captured {meta.get('capture_width')}x{meta.get('capture_height')})",
    ]
    scale = float(meta.get("scale") or 1.0)
    origin_x = int(meta.get("origin_x") or 0)
    origin_y = int(meta.get("origin_y") or 0)
    if scale < 0.999:
        coord_scale = round(1.0 / scale, 6)
        lines.append(
            f"Screenshot Coordinate Scale: {coord_scale} — multiply image pixel coordinates by {coord_scale}, "
            f"then add origin ({origin_x},{origin_y}) before passing to Click, Move, Scroll, or loc=."
        )
    else:
        lines.append(f"Screenshot Origin: ({origin_x},{origin_y}) — image pixel (0, 0) is screen coordinate ({origin_x},{origin_y}).")
    windows = meta.get("windows") or []
    if windows:
        lines.append("Opened Windows:")
        for w in windows:
            lines.append(
                f"- [id={w.get('window_id')}] title={w.get('title')!r} class={w.get('class_name')!r} "
                f"pid={w.get('pid')} rect={w.get('rect')} minimized={w.get('minimized')}"
            )
    else:
        lines.append("Opened Windows: (none)")
    if meta.get("failed_windows"):
        lines.append(f"Capture warnings: {meta.get('failed_windows')}")
    if saved_path:
        lines.append(f"Screenshot Saved To: {saved_path}")
    if note:
        lines.append(note)
    return "\n".join(lines)
