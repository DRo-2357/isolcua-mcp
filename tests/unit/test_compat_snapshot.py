"""Unit tests for snapshot formatting helpers and static safety invariants."""

from __future__ import annotations

import ast
import importlib.util
import io
from pathlib import Path

import pytest
from PIL import Image

from windows_mcp_isolated.compat.snapshot_format import (
    annotate_and_label,
    clean_text,
    remove_private_use_chars,
    repair_surrogates,
    save_screenshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "windows_mcp_isolated"

BANNED_CALLS = {
    "SetCursorPos",
    "SetCursorPosEx",
    "mouse_event",
    "keybd_event",
    "SendInput",
    "BitBlt",
    "ImageGrab",
    "grab",
}
BANNED_IMPORTS = {"mss", "dxcam", "PIL.ImageGrab", "windows_mcp"}


def test_text_cleaning() -> None:
    assert repair_surrogates("\ud83d\ude00") == "😀"
    assert "\ufffd" in repair_surrogates("a\ud800b")
    assert remove_private_use_chars("x\ue000y") == "xy"
    assert clean_text({"a": "x\ue000y", "b": ["ok"]}) == {"a": "xy", "b": ["ok"]}


def test_annotate_and_label() -> None:
    png = io.BytesIO()
    Image.new("RGB", (200, 100), (255, 255, 255)).save(png, format="PNG")
    meta = {
        "scale": 1.0,
        "origin_x": 10,
        "origin_y": 20,
        "capture_width": 200,
        "capture_height": 100,
        "windows": [{"window_id": 1, "title": "T", "class_name": "C", "pid": 1, "rect": {}}],
        "failed_windows": [],
    }
    uia_state = {
        "elements": [
            {
                "node_id": "w1-n1",
                "window_id": 1,
                "window_name": "T",
                "name": "OK",
                "control_type": "Button",
                "rect": {"left": 30, "top": 40, "right": 80, "bottom": 60, "width": 50, "height": 20},
                "center": [55, 50],
                "enabled": True,
            }
        ],
        "scrollables": [],
        "texts": [{"text": "OK", "window_id": 1, "window_name": "T"}],
    }
    out_png, labels, summary = annotate_and_label(png_bytes=png.getvalue(), meta=meta, uia_state=uia_state)
    assert out_png[:8] == b"\x89PNG\r\n\x1a\n"
    assert labels[1]["x"] == 55 and labels[1]["y"] == 50 and labels[1]["node_id"] == "w1-n1"
    assert "Interactive / Scrollable Elements" in summary
    assert "[1] Button name='OK'" in summary
    assert "Text Summary: OK" in summary


def test_save_screenshot_never_overwrites(tmp_path: Path) -> None:
    data = b"\x89PNG\r\n\x1a\nfake"
    saved = save_screenshot(data, str(tmp_path / "shot"))
    assert saved.endswith(".png")
    assert Path(saved).read_bytes() == data
    with pytest.raises(FileExistsError):
        save_screenshot(data, saved)
    with pytest.raises(ValueError):
        save_screenshot(data, "relative/path.png")


def test_runtime_contains_no_banned_global_input_or_capture_apis() -> None:
    for path in list((SRC_ROOT / "runtime").glob("*.py")) + list((SRC_ROOT / "bridge").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
                assert name not in BANNED_CALLS, f"Banned API call {name} in {path.name}"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in BANNED_IMPORTS, f"Banned import {alias.name} in {path.name}"
            if isinstance(node, ast.ImportFrom) and node.module:
                for banned in BANNED_IMPORTS:
                    assert node.module != banned, f"Banned import {node.module} in {path.name}"


def test_project_environment_does_not_install_or_import_windows_mcp() -> None:
    assert importlib.util.find_spec("windows_mcp") is None
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"windows-mcp"' not in pyproject
    lock = (REPO_ROOT / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "windows-mcp"' not in lock
