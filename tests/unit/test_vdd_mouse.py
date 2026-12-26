"""WP3 mouse tests: click/hold/double-click/drag, pointer updates, transparency, popup limits."""

from __future__ import annotations

import pytest

from _vdd_input_fixtures import _Rect, make_world

from windows_mcp_isolated.controller import virtual_desktop_manager as vdm
from windows_mcp_isolated.errors import UNSUPPORTED_INTERACTION, WMISError


def test_double_click_sequence_has_no_extra_down(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    for button, down, up, dbl, mk in (
        ("left", fake.WM_LBUTTONDOWN, fake.WM_LBUTTONUP, fake.WM_LBUTTONDBLCLK, 0x0001),
        ("right", fake.WM_RBUTTONDOWN, fake.WM_RBUTTONUP, fake.WM_RBUTTONDBLCLK, 0x0002),
        ("middle", fake.WM_MBUTTONDOWN, fake.WM_MBUTTONUP, fake.WM_MBUTTONDBLCLK, 0x0010),
    ):
        fake.posts.clear()
        result = manager.click(sid, 1950, 50, button=button, clicks=2)
        assert result["ok"] is True and result["verified"] == "unverified"
        msgs = [(m, w) for _, m, w, _ in fake.posts]
        assert [m for m, _ in msgs] == [fake.WM_MOUSEMOVE, down, up, dbl, up]
        assert [w for _, w in msgs] == [0, mk, 0, mk, 0]
        assert sum(1 for m, _ in msgs if m == down) == 1, "second down/up pair must be gone"
        session = manager._get_session(sid)
        assert session.pointer["down"] is False
        # Single click / hover / triple click.
        fake.posts.clear()
        manager.click(sid, 1950, 50, button=button, clicks=1)
        assert [m for _, m, _, _ in fake.posts] == [fake.WM_MOUSEMOVE, down, up]
        fake.posts.clear()
        hover = manager.click(sid, 1950, 50, clicks=0)
        assert [m for _, m, _, _ in fake.posts] == [fake.WM_MOUSEMOVE]
        assert fake.posts[0][2] == 0
        assert hover["clicks"] == 0 and session.pointer["action"] == "move" and session.pointer["down"] is False
        fake.posts.clear()
        manager.click(sid, 1950, 50, button=button, clicks=3)
        assert [m for _, m, _, _ in fake.posts] == [fake.WM_MOUSEMOVE, down, up, dbl, up, dbl, up]


def test_hold_keeps_pointer_down_until_release(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    session = manager._get_session(sid)
    seen_down_during_sleep: list[bool] = []
    sleeps: list[float] = []

    def fake_sleep(seconds):
        seen_down_during_sleep.append(bool(session.pointer["down"]))
        sleeps.append(float(seconds))

    monkeypatch.setattr(vdm.time, "sleep", fake_sleep)
    fake.posts.clear()
    result = manager.click(sid, 1950, 50, button="left", clicks=1, hold_ms=250)
    assert result["hold_ms"] == 250
    hold_sleeps = [value for value, down in zip(sleeps, seen_down_during_sleep) if down]
    assert abs(sum(hold_sleeps) - 0.25) < 1e-6
    assert seen_down_during_sleep[: len(seen_down_during_sleep) - 1] and all(seen_down_during_sleep[:-1])
    assert seen_down_during_sleep[-1] is False  # after-action settle sleep happens after release
    msgs = [m for _, m, _, _ in fake.posts]
    # Hold presses directly: a zero-button hover move would make Chromium call
    # TrackMouseEvent(TME_LEAVE) and Windows post WM_MOUSELEAVE (physical cursor not
    # on the VDD), which cancels page long-press timers (e.g. Bilibili triple like).
    assert msgs[0] == fake.WM_LBUTTONDOWN and msgs[-1] == fake.WM_LBUTTONUP
    assert all(m in {fake.WM_MOUSEMOVE, fake.WM_LBUTTONDOWN, fake.WM_LBUTTONUP} for m in msgs)
    assert not any(m == fake.WM_MOUSEMOVE and w == 0 for _, m, w, _ in fake.posts)
    # Keep-alive moves during hold carry MK_LBUTTON.
    assert any(m == fake.WM_MOUSEMOVE and w == 0x0001 for _, m, w, _ in fake.posts)
    assert session.pointer["down"] is False and session.pointer["press_seq"] >= 1


@pytest.mark.parametrize("button,mk,down,up", [
    ("left", 0x0001, 0x0201, 0x0202),
    ("middle", 0x0010, 0x0207, 0x0208),
    ("right", 0x0002, 0x0204, 0x0205),
])
def test_drag_generic_buttons_moves_and_pointer(tmp_path, monkeypatch: pytest.MonkeyPatch, button, mk, down, up) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    session = manager._get_session(sid)
    sleep_calls: list[float] = []
    monkeypatch.setattr(vdm.time, "sleep", lambda s: sleep_calls.append(float(s)))
    fake.posts.clear()
    result = manager.drag(sid, (1950, 50), (2250, 50), button=button, steps=5, duration_ms=100)
    assert result["ok"] is True and result["verified"] == "unverified"
    assert result["button"] == button and result["steps"] == 5 and result["duration_ms"] == 100.0
    assert result["from"] == [1950, 50] and result["to"] == [2250, 50]
    msgs = fake.posts
    # move, down, 5 moves (points[1:] including target), up => 8 messages
    assert len(msgs) == 2 + 5 + 1
    assert msgs[0][1] == fake.WM_MOUSEMOVE and msgs[0][2] == 0
    assert msgs[1][1] == down and msgs[1][2] == mk
    assert msgs[-1][1] == up and msgs[-1][2] == 0
    assert all(h == 555 for h, _, _, _ in fake.posts)
    xs = []
    for idx, (hwnd, msg, wparam, lparam) in enumerate(msgs[2:-1]):
        assert msg == fake.WM_MOUSEMOVE and wparam == mk
        cx, cy = lparam & 0xFFFF, (lparam >> 16) & 0xFFFF
        xs.append(1920 + cx)
        assert cy == 50
    assert xs == sorted(xs) and len(set(xs)) > 1 and xs[-1] == 2250
    assert result["limitations"]
    assert session.pointer["down"] is False and session.pointer["action"] == "drag"
    assert (session.pointer["x"], session.pointer["y"]) == (2250, 50)
    assert session.pointer["seq"] >= 7
    step_sleeps = [item for item in sleep_calls if item < 0.1]
    assert len(step_sleeps) == 4 and all(abs(item - 0.02) < 1e-6 for item in step_sleeps)


def test_drag_with_hold_presses_before_any_move(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(vdm.time, "sleep", lambda s: sleeps.append(float(s)))
    fake.posts.clear()
    result = manager.drag(sid, (1950, 50), (1950, 50), button="left", steps=1, hold_ms=150, duration_ms=0)
    assert result["hold_ms"] == 150
    assert sleeps and sleeps[0] == 0.15  # press hold happens before the after-action settle sleep
    msgs = [(m, w) for _, m, w, _ in fake.posts]
    assert msgs[0] == (fake.WM_LBUTTONDOWN, 0x0001)
    assert not any(m == fake.WM_MOUSEMOVE and w == 0 for m, w in msgs)
    assert msgs[-1] == (fake.WM_LBUTTONUP, 0)


def test_drag_default_steps_and_duration(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    monkeypatch.setattr(vdm.time, "sleep", lambda s: None)
    result = manager.drag(sid, (1950, 50), (2310, 50))
    assert result["steps"] == 30  # 360 / 12
    assert result["duration_ms"] == 480.0  # 30 * 16


def test_drag_cross_window_and_outside_rejected_before_down(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.windows[555]["rect"] = _Rect(1920, 0, 2400, 1080)
    fake.windows[800] = {"pid": 9999, "class": "Notepad", "title": "Other", "parent": 0, "rect": _Rect(2400, 0, 3500, 1080), "exstyle": 0, "visible": True}
    fake.top_windows = [555, 800]
    fake.roots[800] = 800
    fake.posts.clear()
    with pytest.raises(WMISError) as excinfo:
        manager.drag(sid, (1950, 50), (2500, 50), steps=4)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert fake.posts == []
    with pytest.raises(WMISError) as excinfo:
        manager.drag(sid, (1950, 50), (3900, 50), steps=4)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert fake.posts == []
    # Blank area / shell is rejected before any button down too.
    fake.windows[555]["rect"] = _Rect(1920, 0, 2400, 1080)
    fake.top_windows = [555, 800]
    fake.windows[800]["rect"] = _Rect(2400, 0, 3500, 1080)
    with pytest.raises(WMISError):
        manager.drag(sid, (1950, 50), (3700, 50), steps=4)
    assert fake.posts == []


def test_drag_midway_invalid_path_releases_button_and_raises(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    monkeypatch.setattr(vdm.time, "sleep", lambda s: None)
    fake.posts.clear()
    # Pre-validation sees the same root everywhere; after two moves the path crosses to another root.
    def hook(count):
        if count >= 3:  # initial move + 2 drag moves
            fake.roots[555] = 999
            fake.roots[600] = 999
            fake.roots[601] = 999
            fake.roots[602] = 999
            fake.roots[603] = 999

    fake.mid_drag_hook = hook
    start_root = fake.roots[555]
    with pytest.raises(WMISError) as excinfo:
        manager.drag(sid, (1950, 50), (3500, 50), steps=10, duration_ms=0)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert fake.posts[-1][1] == fake.WM_LBUTTONUP
    assert any(msg == fake.WM_LBUTTONDOWN for _, msg, _, _ in fake.posts)
    session = manager._get_session(sid)
    assert session.pointer["down"] is False
    assert start_root == 555


def test_transparent_child_is_skipped(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    session = manager._get_session(sid)
    # Point inside child 600 is covered by WS_EX_TRANSPARENT child 604 listed first.
    target = manager._target_at(session, 2100, 120)
    assert target == 600
    fake.posts.clear()
    manager.click(sid, 2100, 120)
    assert all(hwnd == 600 for hwnd, _, _, _ in fake.posts)


def test_win11_desktop_popup_limitation_is_reported(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.windows[900] = {
        "pid": 4242,
        "class": "Microsoft.UI.Content.PopupWindowSiteBridge",
        "title": "Desktop menu",
        "parent": 0,
        "rect": _Rect(2000, 700, 2300, 900),
        "exstyle": 0,
        "visible": True,
    }
    fake.top_windows = [900, 555]
    fake.roots[900] = 900
    result = manager.click(sid, 2100, 750)
    assert result["ok"] is True
    assert "win11_desktop_popup_posted_mouse_unsupported" in result.get("limitations", [])
    assert "Shift+F10" in result.get("note", "")
    assert any(h == 900 for h, _, _, _ in fake.posts)


def test_mouse_move_and_hold_helpers(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    monkeypatch.setattr(vdm.time, "sleep", lambda s: None)
    fake.posts.clear()
    moved = manager.mouse_move(sid, 1950, 50)
    assert moved["ok"] is True and moved["clicks"] == 0
    assert manager._get_session(sid).pointer["action"] == "move"
    fake.posts.clear()
    held = manager.hold(sid, 1950, 50, button="right", hold_ms=120)
    assert held["hold_ms"] == 120 and held["button"] == "right"
    assert any(m == fake.WM_RBUTTONDOWN for _, m, _, _ in fake.posts)
