"""Unit tests for virtual-display window move/restore helpers."""

from __future__ import annotations

import pytest

from windows_mcp_isolated.controller import window_mover
from windows_mcp_isolated.runtime import desktop_api as api


def _display() -> dict:
    return {
        "device": "\\\\.\\DISPLAY2",
        "rect": {"left": 1920, "top": 0, "right": 3840, "bottom": 1080, "width": 1920, "height": 1080},
        "work_rect": {"left": 1920, "top": 0, "right": 3840, "bottom": 1080, "width": 1920, "height": 1080},
        "primary": False,
        "dpi": 96,
        "safe": True,
    }


def test_move_rejects_minimized_window(monkeypatch) -> None:
    monkeypatch.setattr(api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(api, "is_iconic", lambda hwnd: True)
    with pytest.raises(window_mover.WindowMoveError) as excinfo:
        window_mover.move_window_to_display(10, _display())
    assert excinfo.value.reason == "window_minimized"


def test_move_rejects_unsafe_display(monkeypatch) -> None:
    monkeypatch.setattr(api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(api, "is_iconic", lambda hwnd: False)
    display = _display()
    display["safe"] = False
    with pytest.raises(window_mover.WindowMoveError) as excinfo:
        window_mover.move_window_to_display(10, display)
    assert excinfo.value.reason == "virtual_display_unavailable"


def test_move_and_restore_with_mocked_api(monkeypatch) -> None:
    state = {
        "rect": {"left": 100, "top": 80, "right": 1100, "bottom": 780, "width": 1000, "height": 700},
        "monitor": "\\\\.\\DISPLAY1",
        "placement": {
            "flags": 0,
            "showCmd": 1,
            "ptMinPosition": {"x": -1, "y": -1},
            "ptMaxPosition": {"x": -1, "y": -1},
            "rcNormalPosition": {"left": 100, "top": 80, "right": 1100, "bottom": 780, "width": 1000, "height": 700},
        },
    }

    def _rect(left: int, top: int, right: int, bottom: int) -> api.RECT:
        return api.RECT(left, top, right, bottom)

    def _set_placement(hwnd: int, placement: dict) -> bool:
        state["placement"] = dict(placement)
        normal = placement["rcNormalPosition"]
        state["rect"] = dict(normal)
        target = _display()["rect"]
        if target["left"] <= normal["left"] < target["right"]:
            state["monitor"] = "\\\\.\\DISPLAY2"
        else:
            state["monitor"] = "\\\\.\\DISPLAY1"
        return True

    monkeypatch.setattr(api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(api, "is_zoomed", lambda hwnd: False)
    monkeypatch.setattr(api, "get_window_pid", lambda hwnd: 1234)
    monkeypatch.setattr(api, "get_class_name", lambda hwnd: "TestWindow")
    monkeypatch.setattr(api, "get_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(api, "get_window_rect", lambda hwnd: _rect(**{k: state["rect"][k] for k in ("left", "top", "right", "bottom")}))
    monkeypatch.setattr(api, "get_window_placement", lambda hwnd: dict(state["placement"]))
    monkeypatch.setattr(api, "set_window_placement", _set_placement)
    monkeypatch.setattr(api, "monitor_from_window", lambda hwnd: {"device": state["monitor"]})
    monkeypatch.setattr(api, "set_window_pos", lambda *a, **k: True)

    result = window_mover.move_window_to_display(10, _display(), timeout_s=0.1)
    assert result["ok"] is True
    assert state["monitor"] == "\\\\.\\DISPLAY2"
    assert state["rect"]["left"] >= 1920
    saved = result["saved"]
    assert saved["monitor_device"] == "\\\\.\\DISPLAY1"

    restored = window_mover.restore_window(10, saved, timeout_s=0.1)
    assert restored["restored"] is True
    assert state["monitor"] == "\\\\.\\DISPLAY1"
    assert state["placement"]["showCmd"] == 1
    assert state["rect"]["left"] == 100


def test_move_maximized_uses_window_pos_then_placement(monkeypatch) -> None:
    state = {
        "rect": {"left": -11, "top": -11, "right": 2560, "bottom": 1528, "width": 2571, "height": 1539},
        "monitor": "\\\\.\\DISPLAY1",
        "placement": {
            "flags": 2,
            "showCmd": 3,
            "ptMinPosition": {"x": -1, "y": -1},
            "ptMaxPosition": {"x": -1, "y": -1},
            "rcNormalPosition": {"left": 212, "top": 89, "right": 2401, "bottom": 1505, "width": 2189, "height": 1416},
        },
    }
    calls: list[str] = []

    def _set_placement(hwnd: int, placement: dict) -> bool:
        calls.append("placement")
        state["placement"] = dict(placement)
        return True

    def _set_window_pos(hwnd: int, insert_after: int, x: int, y: int, cx: int, cy: int, flags: int) -> bool:
        calls.append(f"pos:{x},{y},{cx},{cy}")
        state["rect"] = {"left": x, "top": y, "right": x + cx, "bottom": y + cy, "width": cx, "height": cy}
        state["monitor"] = "\\\\.\\DISPLAY2" if x >= 1920 else "\\\\.\\DISPLAY1"
        return True

    monkeypatch.setattr(api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(api, "is_zoomed", lambda hwnd: True)
    monkeypatch.setattr(api, "get_window_pid", lambda hwnd: 1234)
    monkeypatch.setattr(api, "get_class_name", lambda hwnd: "Chrome_WidgetWin_1")
    monkeypatch.setattr(api, "get_dpi_for_window", lambda hwnd: 144)
    monkeypatch.setattr(api, "get_window_rect", lambda hwnd: api.RECT(**{k: state["rect"][k] for k in ("left", "top", "right", "bottom")}))
    monkeypatch.setattr(api, "get_window_placement", lambda hwnd: dict(state["placement"]))
    monkeypatch.setattr(api, "set_window_placement", _set_placement)
    monkeypatch.setattr(api, "set_window_pos", _set_window_pos)
    monkeypatch.setattr(api, "monitor_from_window", lambda hwnd: {"device": state["monitor"]})

    result = window_mover.move_window_to_display(10, _display(), timeout_s=0.1)
    assert result["ok"] is True
    assert calls[0] == "pos:1920,0,1920,1080"
    assert "placement" in calls
    assert state["monitor"] == "\\\\.\\DISPLAY2"


def test_restore_window_records_restores_each_window_even_on_partial_failure() -> None:
    records = [
        {"hwnd": 10, "saved": {"pid": 1, "placement": {"showCmd": 1}, "rect": {"left": 1, "top": 2, "width": 30, "height": 40}}},
        {"hwnd": 20, "saved": {"pid": 2, "placement": {"showCmd": 1}, "rect": {"left": 5, "top": 6, "width": 50, "height": 60}}},
        {"hwnd": 30, "saved": None},
    ]
    calls: list[int] = []

    def fake_restore(hwnd: int, saved: dict, *, timeout_s: float = 0.8) -> dict:
        calls.append(int(hwnd))
        return {"restored": int(hwnd) == 20, "reason": "" if int(hwnd) == 20 else "verify_failed", "result_rect": {}}

    results = window_mover.restore_window_records(records, restore_fn=fake_restore)
    assert calls == [10, 20]
    assert [(r["hwnd"], r["restored"], r["reason"]) for r in results] == [
        (10, False, "verify_failed"),
        (20, True, ""),
        (30, False, "record_invalid"),
    ]


def test_move_failure_restores_original_placement(monkeypatch) -> None:
    original = {
        "flags": 0,
        "showCmd": 1,
        "ptMinPosition": {"x": -1, "y": -1},
        "ptMaxPosition": {"x": -1, "y": -1},
        "rcNormalPosition": {"left": 100, "top": 80, "right": 1100, "bottom": 780, "width": 1000, "height": 700},
    }
    calls: list[dict] = []

    monkeypatch.setattr(api, "is_window", lambda hwnd: True)
    monkeypatch.setattr(api, "is_iconic", lambda hwnd: False)
    monkeypatch.setattr(api, "is_zoomed", lambda hwnd: False)
    monkeypatch.setattr(api, "get_window_pid", lambda hwnd: 1234)
    monkeypatch.setattr(api, "get_class_name", lambda hwnd: "TestWindow")
    monkeypatch.setattr(api, "get_dpi_for_window", lambda hwnd: 96)
    monkeypatch.setattr(api, "get_window_rect", lambda hwnd: api.RECT(100, 80, 1100, 780))
    monkeypatch.setattr(api, "get_window_placement", lambda hwnd: dict(original))
    monkeypatch.setattr(api, "monitor_from_window", lambda hwnd: {"device": "\\\\.\\DISPLAY1"})

    def _set_placement(hwnd: int, placement: dict) -> bool:
        calls.append(dict(placement))
        return True

    monkeypatch.setattr(api, "set_window_placement", _set_placement)
    with pytest.raises(window_mover.WindowMoveError) as excinfo:
        window_mover.move_window_to_display(10, _display(), timeout_s=0.05)
    assert excinfo.value.reason == "move_failed"
    assert len(calls) == 2
    assert calls[1]["rcNormalPosition"]["left"] == 100
