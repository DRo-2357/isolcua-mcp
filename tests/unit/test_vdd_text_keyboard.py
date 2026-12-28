"""WP4 tests: direct text insertion, keyboard engine, private clipboard and explicit system clipboard mode."""

from __future__ import annotations

import pytest

from _vdd_input_fixtures import make_world

from windows_mcp_isolated.controller import system_clipboard as sysclip
from windows_mcp_isolated.controller import virtual_desktop_manager as vdm
from windows_mcp_isolated.errors import (
    INPUT_NOT_VERIFIED,
    INVALID_ARGUMENT,
    SHARE_READ_ONLY,
    UNSUPPORTED_INTERACTION,
    WINDOW_NOT_FOUND,
    WMISError,
)


def test_type_insert_uses_em_replacesel_readback_and_never_wm_settext(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    result = manager.type_text(sid, 2100, 120, "你好，我是isolcua", clear=True)
    assert result["ok"] is True
    assert result["method"] == "em_replacesel"
    assert result["verified"] == "readback"
    assert result["target_class"] == "Edit" and result["mode"] == "insert"
    assert result["caret_after"] == [12, 12]
    assert result["length_before"] == 5 and result["length_after"] == 12
    assert fake.windows[600]["content"] == "你好，我是isolcua"
    assert fake.noset_calls == []
    assert not any(msg == fake.WM_SETTEXT for _, msg, _, _ in fake.posts)
    assert any(msg == fake.EM_SETSEL for _, msg, _ in fake.send_calls)
    assert any(msg == fake.EM_REPLACESEL for _, msg, _ in fake.send_calls)
    assert "".join(fake.sent_strings) == "你好，我是isolcua"
    assert manager._get_session(sid).focus_hwnd == 600


def test_type_insert_at_idle_selection_and_caret_positions(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.windows[600]["content"] = "hello world"
    fake.windows[600]["sel"] = (5, 5)
    result = manager.type_text(sid, 2100, 120, " big")
    assert result["verified"] == "readback"
    assert fake.windows[600]["content"] == "hello big world"
    assert result["caret_after"] == [9, 9]
    # idle at a selection replaces the selection
    fake.windows[600]["sel"] = (6, 9)
    manager.type_text(sid, 2100, 120, "small")
    assert fake.windows[600]["content"] == "hello small world"
    # start/end positions
    result = manager.type_text(sid, 2100, 120, ">> ", caret_position="start")
    assert fake.windows[600]["content"] == ">> hello small world"
    assert result["caret_after"] == [3, 3]
    result = manager.type_text(sid, 2100, 120, "!!", caret_position="end")
    assert fake.windows[600]["content"] == ">> hello small world!!"
    assert result["caret_after"] == [22, 22]


def test_type_insert_unicode_surrogate_pair_and_newline_normalization(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.windows[601]["content"] = ""
    fake.windows[601]["sel"] = (0, 0)
    emoji = manager.type_text(sid, 2100, 250, "😀", clear=True)
    assert emoji["verified"] == "readback" and emoji["caret_after"] == [2, 2]
    assert fake.windows[601]["content"] == "😀"
    fake.sent_strings.clear()
    result = manager.type_text(sid, 2100, 250, "a\nb", clear=True)
    assert result["verified"] == "readback"
    assert fake.sent_strings[-1] == "a\rb"
    assert fake.windows[601]["content"] == "a\r\nb"
    assert result["length_after"] == 4


def test_richedit_selection_positions_count_paragraph_break_as_one_unit(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _sid, _fake = make_world(tmp_path, monkeypatch)
    # RichEditD2DPT: WM_GETTEXT reports "line1\r\n" (7 units) while EM_GETSEL after
    # the paragraph break reports 6 (the internal unit count).  The normalized
    # variant must match the real read-back so insert-at-caret stays verified.
    variants = manager._expected_after_insert_variants("line1\r\n", (6, 6), "line2")
    texts = [variant[0] for variant in variants]
    assert "line1\nline2" in texts
    # Real Notepad RichEditD2DPT read-back (exact three lines, Chinese) matches the
    # normalized variant constructed from the internal selection indices.
    variants2 = manager._expected_after_insert_variants("你好，我是isolcua\r\n", (13, 13), "这里是直接键入测试")
    assert "你好，我是isolcua\n这里是直接键入测试" in [variant[0] for variant in variants2]


def test_type_readback_mismatch_is_explicit_failure(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.fail_replace = True
    with pytest.raises(WMISError) as excinfo:
        manager.type_text(sid, 2100, 120, "new", clear=True)
    assert excinfo.value.code == INPUT_NOT_VERIFIED
    assert fake.noset_calls == []


def test_type_press_enter_uses_key_engine_lparam(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    result = manager.type_text(sid, 2100, 120, "line1", clear=True, press_enter=True)
    assert result["verified"] == "readback"
    assert fake.windows[600]["content"] == "line1\r\n"
    downs = [item for item in fake.posts if item[1] == fake.WM_KEYDOWN]
    ups = [item for item in fake.posts if item[1] == fake.WM_KEYUP]
    assert downs and ups
    lparam_down = downs[-1][3]
    lparam_up = ups[-1][3]
    scan = (lparam_down >> 16) & 0xFF
    assert scan == 0x1C and (lparam_down & 1) == 1
    assert (lparam_up & 0xC0000000) == 0xC0000000
    assert ((lparam_up >> 16) & 0xFF) == 0x1C


def test_type_non_edit_streams_wm_char_and_rejects_clear_and_caret(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(vdm.time, "sleep", lambda s: sleeps.append(float(s)))
    fake.posts.clear()
    result = manager.type_text(sid, 2100, 450, "A\n你", mode="char", interval_ms=20)
    assert result["verified"] == "unverifiable" and result["method"] == "post_wm_char"
    chars = [w for _, m, w, _ in fake.posts if m == fake.WM_CHAR]
    assert chars == [ord("A"), 13, ord("你")]
    assert [item for item in sleeps if item < 0.1] == [0.02, 0.02, 0.02]
    assert "unverified" in result["note"]
    fake.posts.clear()
    manager.type_text(sid, 2100, 450, "xy", mode="insert")
    assert [w for _, m, w, _ in fake.posts if m == fake.WM_CHAR] == [ord("x"), ord("y")]
    with pytest.raises(WMISError) as excinfo:
        manager.type_text(sid, 2100, 450, "x", clear=True)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    with pytest.raises(WMISError) as excinfo:
        manager.type_text(sid, 2100, 450, "x", caret_position="start")
    assert excinfo.value.code == UNSUPPORTED_INTERACTION


def test_shortcut_order_lparams_and_extended_keys(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    result = manager.key(sid, "ctrl+shift+s", x=2100, y=120, method="posted")
    assert result["ok"] is True and result["verified"] == "unverified"
    assert result["input_model"] == "posted" and result["limitations"]
    msgs = [(m, w, lp) for _, m, w, lp in fake.posts]
    assert [(m, w) for m, w, _ in msgs] == [
        (fake.WM_KEYDOWN, 0x11),
        (fake.WM_KEYDOWN, 0x10),
        (fake.WM_KEYDOWN, ord("S")),
        (fake.WM_KEYUP, ord("S")),
        (fake.WM_KEYUP, 0x10),
        (fake.WM_KEYUP, 0x11),
    ]
    s_down = msgs[2][2]
    s_up = msgs[3][2]
    assert (s_down & 0xFFFF) == 1
    assert ((s_down >> 16) & 0xFF) == 0x1F
    assert (s_down & 0x01000000) == 0
    assert (s_up & 0xC0000000) == 0xC0000000 and ((s_up >> 16) & 0xFF) == 0x1F
    assert manager._get_session(sid).pointer["action"] == "key"
    assert manager._get_session(sid).focus_hwnd == 600
    # Extended arrow key sets bit 24; numpad divide is extended too.
    fake.posts.clear()
    manager.key(sid, "right", x=2100, y=120, method="posted")
    down = next((w, lp) for _, m, w, lp in fake.posts if m == fake.WM_KEYDOWN)
    assert down[0] == 0x27 and ((down[1] >> 16) & 0xFF) == 0x4D and (down[1] & 0x01000000) == 0x01000000
    fake.posts.clear()
    manager.key(sid, "f5", x=2100, y=120, method="posted")
    assert [(m, w) for _, m, w, _ in fake.posts] == [(fake.WM_KEYDOWN, 0x74), (fake.WM_KEYUP, 0x74)]


def test_shortcut_invalid_arguments(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "not-a-real-key")
    assert excinfo.value.code == INVALID_ARGUMENT
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "a+b")
    assert excinfo.value.code == INVALID_ARGUMENT
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "f5", repeat=2, hold_ms=100)
    assert excinfo.value.code == INVALID_ARGUMENT
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "f5", action="up", repeat=2)
    assert excinfo.value.code == INVALID_ARGUMENT


def test_key_down_up_tracks_pressed_keys_and_repeat_hold(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    fake.posts.clear()
    down = manager.key(sid, "ctrl+a", action="down", x=2100, y=120, method="posted")
    assert down["pressed_keys"] == ["a", "ctrl"]
    assert [(m, w) for _, m, w, _ in fake.posts] == [(fake.WM_KEYDOWN, 0x11), (fake.WM_KEYDOWN, ord("A"))]
    assert manager._get_session(sid).pressed_keys == {"ctrl", "a"}
    fake.posts.clear()
    up = manager.key(sid, "ctrl+a", action="up", method="posted")
    assert up["pressed_keys"] == []
    assert [(m, w) for _, m, w, _ in fake.posts] == [(fake.WM_KEYUP, ord("A")), (fake.WM_KEYUP, 0x11)]
    assert manager._get_session(sid).pressed_keys == set()

    fake.posts.clear()
    rep = manager.key(sid, "f5", repeat=3, x=2100, y=120, method="posted")
    downs = [lp for _, m, _, lp in fake.posts if m == fake.WM_KEYDOWN]
    ups = [lp for _, m, _, lp in fake.posts if m == fake.WM_KEYUP]
    assert len(downs) == 3 and len(ups) == 1
    assert [(lp & 0xFFFF) for lp in downs] == [1, 2, 3]
    assert rep["repeat"] == 3

    fake.posts.clear()
    sleeps: list[float] = []
    monkeypatch.setattr(vdm.time, "sleep", lambda s: sleeps.append(float(s)))
    held = manager.key(sid, "f5", hold_ms=100, x=2100, y=120, method="posted")
    assert held["hold_ms"] == 100
    hold_sleeps = [item for item in sleeps if item < 0.1]
    assert len(hold_sleeps) == 3 and all(abs(item - 0.04) < 1e-9 for item in hold_sleeps[:2])
    assert abs(sum(hold_sleeps) - 0.1) < 1e-6
    downs = [lp for _, m, _, lp in fake.posts if m == fake.WM_KEYDOWN]
    ups = [lp for _, m, _, lp in fake.posts if m == fake.WM_KEYUP]
    assert len(downs) == 3 and len(ups) == 1


def test_key_focus_routing_and_missing_window(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    manager.click(sid, 2100, 120)
    session = manager._get_session(sid)
    assert session.focus_hwnd == 600
    fake.posts.clear()
    manager.key(sid, "enter", method="posted")
    assert {h for h, _, _, _ in fake.posts} == {600}
    fake.closed_windows.add(600)
    fake.top_windows = []
    with pytest.raises(WMISError) as excinfo:
        manager.key(sid, "enter", method="posted")
    assert excinfo.value.code == WINDOW_NOT_FOUND
    # Explicit window_id routing
    fake.closed_windows.clear()
    fake.top_windows = [555]
    fake.posts.clear()
    manager.key(sid, "tab", window_id="win-22b", method="posted")
    assert {h for h, _, _, _ in fake.posts} == {555}


def test_key_observe_scope_rejected(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from _vdd_input_fixtures import _approve_and_wait, _setup_manager

    manager, _, _, _ = _setup_manager(tmp_path / "obs", monkeypatch)
    requested = manager.request_virtual_desktop(scope="observe", window_id="win-22b")
    _approve_and_wait(manager, requested["request"]["id"])
    with pytest.raises(WMISError) as excinfo:
        manager.key("vdd1", "ctrl+a")
    assert excinfo.value.code == SHARE_READ_ONLY


def test_private_clipboard_default_never_touches_system_clipboard(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    for name in ("snapshot_clipboard", "set_clipboard_text", "restore_clipboard"):
        monkeypatch.setattr(sysclip, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("system clipboard must not be called")))

    def no_open(*a, **k):
        raise AssertionError("Win32 clipboard API must not be called in default VDD private mode")

    for name in ("OpenClipboard", "GetClipboardData", "SetClipboardData", "EmptyClipboard"):
        monkeypatch.setattr(sysclip.user32, name, no_open)
    monkeypatch.setattr(sysclip.kernel32, "GlobalAlloc", no_open)
    text = "多行\n中文😀"
    set_result = manager.clipboard_set(sid, text)
    assert set_result["clipboard_mode"] == "private" and set_result["system_clipboard_untouched"] is True
    assert manager.clipboard_get(sid)["text"] == text
    assert manager._get_session(sid).clipboard_text == text
    result = manager.clipboard_paste(sid, 2100, 120, clear=True)
    assert result["ok"] is True and result["clipboard_mode"] == "private"
    assert result["system_clipboard_untouched"] is True and result["verified"] == "readback"
    assert fake.windows[600]["content"] == "多行\r\n中文😀"
    assert "never touches the system clipboard" in result["note"]
    assert fake.noset_calls == []
    # Empty clipboard paste is a no-op.
    manager._get_session(sid).clipboard_text = ""
    empty = manager.clipboard_paste(sid, 2100, 120)
    assert empty["ok"] is True and empty["pasted_chars"] == 0 and empty["method"] == "noop"


def test_system_clipboard_opt_in_restores_original_on_success_and_failure(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, sid, fake = make_world(tmp_path, monkeypatch)
    manager.clipboard_set(sid, "PASTE中文")
    calls: list[object] = []
    state = {"clipboard": "SENTINEL-ORIGINAL"}

    def snapshot():
        calls.append("snapshot")
        return {"had_text": True, "text": state["clipboard"], "formats": [13], "non_text_formats": []}

    def set_text(value):
        calls.append(("set", value))
        state["clipboard"] = value
        fake.system_paste_text = value
        return True

    def restore(snap):
        calls.append("restore")
        state["clipboard"] = snap["text"]
        fake.system_paste_text = snap["text"]
        return True

    monkeypatch.setattr(sysclip, "snapshot_clipboard", snapshot)
    monkeypatch.setattr(sysclip, "set_clipboard_text", set_text)
    monkeypatch.setattr(sysclip, "restore_clipboard", restore)
    result = manager.paste_with_system_clipboard(sid, 2100, 120, clear=True)
    assert result["ok"] is True and result["restored"] is True
    assert result["clipboard_mode"] == "system_temporary"
    assert result["system_clipboard_untouched"] is False
    assert result["verified"] == "readback" and result["method"] == "wm_paste"
    assert fake.windows[600]["content"] == "PASTE中文"
    assert state["clipboard"] == "SENTINEL-ORIGINAL" and fake.system_paste_text == "SENTINEL-ORIGINAL"
    assert [c if isinstance(c, str) else c[0] for c in calls] == ["snapshot", "set", "restore"]

    # Restore failure is reported explicitly.
    calls.clear()
    monkeypatch.setattr(sysclip, "restore_clipboard", lambda snap: (calls.append("restore"), False)[1])
    failed_restore = manager.paste_with_system_clipboard(sid, 2100, 120, clear=True)
    assert failed_restore["ok"] is False and failed_restore["restored"] is False
    assert "failed to restore" in failed_restore["warning"].lower()
    assert "system_clipboard_restore_failed" in failed_restore["limitations"]

    # Paste failure still restores the original clipboard.
    calls.clear()
    state["clipboard"] = "SENTINEL-ORIGINAL"
    monkeypatch.setattr(sysclip, "restore_clipboard", restore)
    monkeypatch.setattr(sysclip, "set_clipboard_text", lambda value: (calls.append(("set", value)), fake.__setattr__("system_paste_text", None), True)[2])
    with pytest.raises(WMISError) as excinfo:
        manager.paste_with_system_clipboard(sid, 2100, 120, clear=True)
    assert excinfo.value.code == UNSUPPORTED_INTERACTION
    assert "restore" in calls and state["clipboard"] == "SENTINEL-ORIGINAL"

    # Non-edit target uses posted Ctrl+V and reports unverified.
    calls.clear()
    monkeypatch.setattr(sysclip, "set_clipboard_text", set_text)
    result = manager.paste_with_system_clipboard(sid, 2100, 450)
    assert result["method"] == "ctrl_v_posted" and result["verified"] == "unverifiable"
    assert result["clipboard_mode"] == "system_temporary" and result["restored"] is True
    assert state["clipboard"] == "SENTINEL-ORIGINAL"
