"""Unit tests for Route 3 transient target-thread keyboard state shortcuts."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from _vdd_input_fixtures import make_world

from windows_mcp_isolated.controller import vdd_input, vdd_keyboard
from windows_mcp_isolated.errors import INVALID_ARGUMENT, UNSUPPORTED_INTERACTION, WINDOW_YIELDED, WMISError

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "windows_mcp_isolated"
BANNED_CALLS = {"SetCursorPos", "mouse_event", "keybd_event", "SendInput", "SetForegroundWindow", "BitBlt"}


def test_keyboard_state_with_modifiers_preserves_other_bytes_and_restores() -> None:
    original = bytes(((index * 7) % 256) for index in range(256))
    spec = vdd_input.parse_shortcut("ctrl+shift+alt+win+a")
    pressed = vdd_keyboard.keyboard_state_with_modifiers(original, spec.modifiers)
    assert len(pressed) == 256
    for index in (0x11, 0xA2, 0x10, 0xA0, 0x12, 0xA4, 0x5B):
        assert pressed[index] == (original[index] | 0x80)
    for index in (0x41, 0x20, 0x00, 0x01):
        assert pressed[index] == original[index]
    # Restoring means applying the saved original bytes again.
    assert vdd_keyboard.keyboard_state_with_modifiers(pressed, []) == pressed
    assert bytes(vdd_input.iter_utf16_units("x"))  # sanity: module imported cleanly
    with pytest.raises(ValueError):
        vdd_keyboard.keyboard_state_with_modifiers(b"short", [])
    with pytest.raises(WMISError):
        vdd_keyboard.keyboard_state_with_modifiers(original, ["not-a-modifier"])


def test_modifier_indices_cover_generic_and_sided_keys() -> None:
    assert vdd_keyboard.modifier_state_indices(vdd_input.key_spec("ctrl")) == (0x11, 0xA2)
    assert vdd_keyboard.modifier_state_indices(vdd_input.key_spec("lctrl")) == (0x11, 0xA2)
    assert vdd_keyboard.modifier_state_indices(vdd_input.key_spec("rctrl")) == (0x11, 0xA3)
    assert vdd_keyboard.modifier_state_indices(vdd_input.key_spec("shift")) == (0x10, 0xA0)
    assert vdd_keyboard.modifier_state_indices(vdd_input.key_spec("alt")) == (0x12, 0xA4)
    assert vdd_keyboard.modifier_state_indices(vdd_input.key_spec("rwin")) == (0x5C,)
    assert vdd_keyboard.vk_to_keyboard_state_index(0x1FF) == 0xFF


def test_resolve_shortcut_method_rules() -> None:
    assert vdd_keyboard.resolve_shortcut_method("auto", action="press", class_names=["Edit", "WmisTestWindowClass"]) == "thread_state"
    assert vdd_keyboard.resolve_shortcut_method("auto", action="press", class_names=["Custom", "Chrome_WidgetWin_1"]) == "thread_state"
    assert vdd_keyboard.resolve_shortcut_method("auto", action="press", class_names=["Button", "Notepad"]) == "posted"
    # auto tries thread_state for press shortcuts that carry modifiers on any target.
    assert vdd_keyboard.resolve_shortcut_method("auto", action="press", class_names=["Button", "Notepad"], has_modifiers=True) == "thread_state"
    assert vdd_keyboard.resolve_shortcut_method("auto", action="down", class_names=["Chrome_WidgetWin_1"]) == "posted"
    assert vdd_keyboard.resolve_shortcut_method("posted", action="press", class_names=["Chrome_WidgetWin_1"]) == "posted"
    assert vdd_keyboard.resolve_shortcut_method("thread_state", action="press", class_names=["Notepad"]) == "thread_state"
    with pytest.raises(ValueError):
        vdd_keyboard.resolve_shortcut_method("bogus", action="press", class_names=["Edit"])


def test_default_auto_thread_state_ctrl_a_selects_edit_text_and_restores(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    original_state = bytes(((index * 5) % 256) for index in range(256))
    fake.keyboard_state = original_state
    fake.posts.clear()
    result = manager.key(sid, "ctrl+a", x=2100, y=120)
    assert result["ok"] is True and result["verified"] == "unverified"
    assert result["method"] == "thread_state" and result["requested_method"] == "auto"
    assert result["input_model"] == "posted+thread_key_state"
    assert result["keyboard_state_applied"] is True and result["keyboard_state_restored"] is True
    assert result["focus_redirected"] is True and result["focus_restored"] is True
    assert result["focus_message_sent"] is False
    assert result["target_hwnd"] == 600 and result["target_class"] == "Edit"
    assert any("GetAsyncKeyState" in item for item in result["limitations"])
    assert fake.posts == []
    # Ctrl down, A down (applied control high bit), A up, Ctrl up, all synchronous.
    vks = [(msg, vk) for _, msg, vk, _, _ in fake.sent_key_messages]
    assert vks == [
        (fake.WM_KEYDOWN, 0x11),
        (fake.WM_KEYDOWN, ord("A")),
        (fake.WM_KEYUP, ord("A")),
        (fake.WM_KEYUP, 0x11),
    ]
    assert all(state[0x11] & 0x80 for _, _, _, _, state in fake.sent_key_messages)
    assert fake.windows[600]["sel"] == (0, 5)
    assert fake.keyboard_state == original_state
    assert fake.attach_calls == [(True, 1, 7000), (False, 1, 7000)]
    assert fake.set_focus_calls[0] == 600
    assert fake.set_focus_calls[-1] == 0
    assert fake.focus_state[7000]["focus_hwnd"] == 0


def test_explicit_thread_state_on_chromium_window_uses_sync_sequence(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    fake.sent_key_messages.clear()
    result = manager.key(sid, "ctrl+f", window_id="win-22b", method="thread_state")
    assert result["method"] == "thread_state" and result["target_hwnd"] == 555
    assert result["target_class"] == "Chrome_WidgetWin_1"
    assert [(msg, vk) for _, msg, vk, _, _ in fake.sent_key_messages] == [
        (fake.WM_KEYDOWN, 0x11),
        (fake.WM_KEYDOWN, ord("F")),
        (fake.WM_KEYUP, ord("F")),
        (fake.WM_KEYUP, 0x11),
    ]
    assert fake.posts == [] and fake.keyboard_state == bytes(256)
    # Extended lParms are still generated (F is normal, right was tested earlier for posted).
    assert all(lparam != 0 for _, _, _, lparam, _ in fake.sent_key_messages)


def test_posted_method_and_auto_fallback_for_unverified_classes(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    result = manager.key(sid, "ctrl+shift+s", x=2100, y=120, method="posted")
    assert result["method"] == "posted" and result["input_model"] == "posted"
    assert result["keyboard_state_applied"] is False
    assert result["transport"] == "win32_post_message"
    assert len(fake.posts) == 6 and fake.attach_calls == [] and fake.sent_key_messages == []

    # A non-Chromium, non-EDIT top-level window with a modifier shortcut: auto tries thread_state first.
    fake.windows[555]["class"] = "Notepad"
    fake.posts.clear()
    fake.attach_calls.clear()
    auto = manager.key(sid, "ctrl+f", window_id="win-22b")
    assert auto["method"] == "thread_state" and auto["requested_method"] == "auto"
    assert auto["fallback_reason"] is None and fake.posts == [] and fake.attach_calls
    # Plain keys (no modifiers) on non-eligible classes stay on posted in auto mode.
    fake.posts.clear()
    fake.attach_calls.clear()
    plain = manager.key(sid, "f5", window_id="win-22b")
    assert plain["method"] == "posted" and plain["requested_method"] == "auto"
    assert fake.posts and fake.attach_calls == []
    # Explicit thread_state still forces the engine on an otherwise unsupported class.
    fake.posts.clear()
    forced = manager.key(sid, "ctrl+f", window_id="win-22b", method="thread_state")
    assert forced["method"] == "thread_state" and fake.posts == []
    assert fake.sent_key_messages
    # auto falls back to posted with an explicit fallback_reason when thread_state really fails.
    fake.posts.clear()
    fake.fail_attach = True
    try:
        fallback = manager.key(sid, "ctrl+f", window_id="win-22b")
    finally:
        fake.fail_attach = False
    assert fallback["method"] == "posted" and fallback["requested_method"] == "auto"
    assert fallback["fallback_reason"] and "attach_thread_input_failed" in fallback["fallback_reason"]
    assert fallback["input_model"] == "posted" and fake.posts
    assert any("fell back" in item for item in fallback["limitations"])


def test_thread_state_without_transient_focus_continues_lightweight_for_qt(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.windows[555]["class"] = "Qt51514QWindowIcon"
    fake.fail_set_focus = True
    fake.posts.clear()
    fake.sent_key_messages.clear()
    fake.attach_calls.clear()
    result = manager.key(sid, "ctrl+enter", window_id="win-22b", method="thread_state")
    assert result["method"] == "thread_state" and result["input_model"] == "posted+thread_key_state"
    assert result["keyboard_state_applied"] is True and result["keyboard_state_restored"] is True
    assert result["focus_redirected"] is False and result["focus_redirect_failed"] is True
    assert result["focus_message_sent"] is True
    assert result["focus_restored"] is True and result["fallback_reason"] is None
    assert result["target_class"] == "Qt51514QWindowIcon"
    focus_index = fake.send_calls.index((555, 0x0007, 0))
    first_key_index = next(
        index for index, item in enumerate(fake.send_calls) if item[1] in (fake.WM_KEYDOWN, fake.WM_KEYUP)
    )
    assert focus_index < first_key_index
    vks = [(msg, vk) for _, msg, vk, _, _ in fake.sent_key_messages]
    assert vks == [
        (fake.WM_KEYDOWN, 0x11),
        (fake.WM_KEYDOWN, 0x0D),
        (fake.WM_KEYUP, 0x0D),
        (fake.WM_KEYUP, 0x11),
    ]
    assert all(state[0x11] & 0x80 for _, _, _, _, state in fake.sent_key_messages)
    assert fake.keyboard_state == bytes(256)
    assert fake.attach_calls == [(True, 1, 7000), (False, 1, 7000)]
    assert fake.posts == []
    assert any("WM_SETFOCUS" in item for item in result["limitations"])
    # auto on the same Qt target selects thread_state and also succeeds lightweight.
    fake.sent_key_messages.clear()
    auto = manager.key(sid, "ctrl+enter", window_id="win-22b")
    assert auto["method"] == "thread_state" and auto["requested_method"] == "auto"
    assert auto["fallback_reason"] is None and auto["focus_redirect_failed"] is True
    assert auto["focus_message_sent"] is True
    assert auto["keyboard_state_applied"] is True and fake.sent_key_messages


def test_auto_thread_state_window_yielded_does_not_fall_back_to_posted(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    fake.attach_calls.clear()
    fake.last_input_age = 10
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", x=2100, y=120)
    assert excinfo.value.code == WINDOW_YIELDED
    assert fake.posts == [] and fake.attach_calls == []


def test_auto_action_down_up_stays_posted_and_explicit_thread_state_rejects(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    down = manager.key(sid, "ctrl+a", action="down", x=2100, y=120)
    assert down["method"] == "posted" and down["requested_method"] == "auto"
    assert [(msg, vk) for _, msg, vk, _ in fake.posts] == [(fake.WM_KEYDOWN, 0x11), (fake.WM_KEYDOWN, ord("A"))]
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", action="down", method="thread_state")
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", method="bogus")
    assert excinfo.value.code == INVALID_ARGUMENT


def test_thread_state_repeat_and_hold_work_without_post_message(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    fake.sent_key_messages.clear()
    rep = manager.key(sid, "f5", repeat=3, x=2100, y=120, method="thread_state")
    assert rep["method"] == "thread_state" and rep["repeat"] == 3
    downs = [(vk, lp) for _, msg, vk, lp, _ in fake.sent_key_messages if msg == fake.WM_KEYDOWN]
    ups = [(vk, lp) for _, msg, vk, lp, _ in fake.sent_key_messages if msg == fake.WM_KEYUP]
    assert [vk for vk, _ in downs] == [0x74, 0x74, 0x74]
    assert [(lp & 0xFFFF) for _, lp in downs] == [1, 2, 3]
    assert len(ups) == 1 and fake.posts == []
    fake.sent_key_messages.clear()
    sleeps: list[float] = []
    import windows_mcp_isolated.controller.vdd_keyboard as kb

    monkeypatch.setattr(kb.time, "sleep", lambda value: sleeps.append(float(value)))
    held = manager.key(sid, "f5", hold_ms=100, x=2100, y=120, method="thread_state")
    assert held["hold_ms"] == 100
    hold_sleeps = [item for item in sleeps if item < 0.1]
    assert len(hold_sleeps) == 3 and all(abs(item - 0.04) < 1e-9 for item in hold_sleeps[:2])
    downs = [item for item in fake.sent_key_messages if item[1] == fake.WM_KEYDOWN]
    assert len(downs) == 3 and len([item for item in fake.sent_key_messages if item[1] == fake.WM_KEYUP]) == 1


def test_thread_state_safety_rejections_leave_state_untouched(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    # Same thread as controller.
    fake.thread_ids[600] = 1
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", x=2100, y=120, method="thread_state")
    assert excinfo.value.code == UNSUPPORTED_INTERACTION and excinfo.value.details["reason"] == "same_thread"
    assert fake.attach_calls == [] and fake.set_keyboard_calls == []
    fake.thread_ids[600] = 7000

    # Target/same-process window owns the physical foreground.
    fake.foreground = 555
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", x=2100, y=120, method="thread_state")
    assert excinfo.value.code == WINDOW_YIELDED
    assert "target_foreground" in excinfo.value.details["reasons"]
    assert fake.attach_calls == [] and fake.set_keyboard_calls == []
    fake.foreground = 0

    # Recent physical user input.
    fake.last_input_age = 10
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", x=2100, y=120, method="thread_state")
    assert excinfo.value.code == WINDOW_YIELDED
    assert "user_input_recent" in excinfo.value.details["reasons"]
    assert fake.attach_calls == []
    fake.last_input_age = 10_000_000

    # Shell/system window refusal (direct preflight lock helper).
    fake.windows[557] = {"pid": 4242, "class": "Progman", "title": "Desktop", "parent": 0, "rect": fake.windows[555]["rect"], "exstyle": 0, "visible": True}
    fake.roots[557] = 557
    fake.thread_ids[557] = 7000
    session = manager._get_session(sid)
    with pytest.raises(WMISError) as excinfo:
        manager._send_shortcut_locked(session, 557, vdd_input.parse_shortcut("ctrl+a"), method="thread_state")
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "shell/system" in str(excinfo.value).lower()

    # Controller's own process refusal.
    fake.windows[558] = {"pid": 12345, "class": "Chrome_WidgetWin_1", "title": "Own", "parent": 0, "rect": fake.windows[555]["rect"], "exstyle": 0, "visible": True}
    fake.roots[558] = 558
    fake.thread_ids[558] = 7000
    with pytest.raises(WMISError) as excinfo:
        manager._send_shortcut_locked(session, 558, vdd_input.parse_shortcut("ctrl+a"), method="thread_state")
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "own process" in str(excinfo.value).lower() or "controller" in str(excinfo.value).lower()
    assert fake.attach_calls == []


def test_thread_state_failure_restores_keyboard_state_focus_and_detaches(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    original_state = bytes(((index * 11) % 256) for index in range(256))
    fake.keyboard_state = original_state
    fake.fail_key_send_after = 2
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", x=2100, y=120, method="thread_state")
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert excinfo.value.details["reason"] == "send_message_timeout"
    assert fake.keyboard_state == original_state
    assert fake.set_keyboard_calls[-1] == original_state
    assert fake.attach_calls[0] == (True, 1, 7000)
    assert fake.attach_calls[-1] == (False, 1, 7000)
    assert fake.set_focus_calls[-1] == 0
    assert fake.focus_state[7000]["focus_hwnd"] == 0


def test_thread_state_attach_or_set_state_failure_is_explicit(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.fail_attach = True
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", x=2100, y=120, method="thread_state")
    assert excinfo.value.details["reason"] == "attach_thread_input_failed"
    assert fake.set_keyboard_calls == [] and fake.sent_key_messages == []
    fake.fail_attach = False
    fake.fail_set_state = True
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "ctrl+a", x=2100, y=120, method="thread_state")
    assert excinfo.value.details["reason"] == "set_keyboard_state_failed"
    assert fake.attach_calls[-1][0] is False
    assert fake.sent_key_messages == []


def test_classic_edit_ctrl_a_uses_setsel_fallback_when_native_message_did_not_select(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.thread_state_ctrl_a_selects = False
    fake.windows[600]["content"] = "hello"
    fake.windows[600]["sel"] = (5, 5)
    result = manager.key(sid, "ctrl+a", x=2100, y=120)
    assert result["method"] == "thread_state"
    assert result["text_select_all_fallback"] is True
    assert result["text_select_all_verified"] is True
    assert result["limitations"] or result["note"]
    assert fake.windows[600]["sel"] == (0, 5)
    assert any(msg == fake.EM_SETSEL for _, msg, _ in fake.send_calls)
    assert "EM_SETSEL" in result["note"]
    # Non-ctrl+a shortcuts never get the EM_SETSEL compatibility fallback.
    fake.thread_state_ctrl_a_selects = True
    fake.send_calls.clear()
    fake.windows[600]["sel"] = (3, 3)
    other = manager.key(sid, "ctrl+c", x=2100, y=120)
    assert other["text_select_all_fallback"] is False
    assert not any(msg == fake.EM_SETSEL for _, msg, _ in fake.send_calls)


def test_focus_restore_failure_is_reported_without_false_success_or_hidden_keyboard_state(tmp_path, monkeypatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    original_state = bytes(((index * 13) % 256) for index in range(256))
    fake.keyboard_state = original_state
    fake.fail_clear_focus = True
    result = manager.key(sid, "ctrl+a", x=2100, y=120)
    assert result["ok"] is True and result["verified"] == "unverified"
    assert result["keyboard_state_restored"] is True and fake.keyboard_state == original_state
    assert result["focus_redirected"] is True and result["focus_restored"] is False
    assert any("focus could not be fully restored" in item for item in result["limitations"])
    assert "could not be fully restored" in result["note"]
    assert fake.attach_calls[-1] == (False, 1, 7000)


def test_thread_state_engine_contains_no_physical_input_or_foreground_calls() -> None:
    path = SRC_ROOT / "controller" / "vdd_keyboard.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            assert name not in BANNED_CALLS, f"forbidden call {name} in vdd_keyboard.py"
