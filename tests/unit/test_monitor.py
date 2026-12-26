"""Offscreen tests for the native monitor window and process launch wiring."""

from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QInputMethodEvent, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.preview_broker import PreviewBroker
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.monitor.app import MonitorWindow
from windows_mcp_isolated.monitor.client import PreviewClient
from windows_mcp_isolated.preview.server import PreviewServer


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_window(debug: bool = False) -> MonitorWindow:
    _app()
    client = PreviewClient(1, "test-token")
    return MonitorWindow(client, debug=debug)


def _status(owner: str = "user", *, pending: dict | None = None, state: str = "running") -> dict:
    control = {
        "owner": owner,
        "state": "pending" if pending and owner != "ai" else owner,
        "pending_request": pending,
        "last_end_reason": None,
    }
    return {
        "state": state,
        "control_owner": owner,
        "control": control,
        "settings": {"preview_resolution": "1080p"},
        "preview": {"resolution": "1080p", "fps_actual": 10.0, "fps_target": 10.0},
    }


def test_main_window_tools_only_and_hidden_debug_by_default() -> None:
    window = _make_window(debug=False)
    try:
        window._on_state(_status("user"))
        assert window.diag_btn is None
        assert window.video._diag_label.isHidden()
        assert window._owner == "user"
        assert window.video._user_control is True
        assert window.allow_btn.isHidden() and window.deny_btn.isHidden()
        assert window.takeover_btn.isHidden()
        assert "你在控制" in window.status_label.text()
        assert window.resolution_combo.currentData() == "1080p"
        assert "帧率" in window.fps_label.text()
        jpeg = _jpeg_bytes(320, 200)
        for seq in (1, 2, 3):
            window._on_frame({"seq": seq, "width": 320, "height": 200, "capture_width": 320, "capture_height": 200, "stale": False}, jpeg)
        assert window.fps_label.text() == "帧率 3.0 · 新画面 3.0 fps"
        # A repeated stale frame must not be counted as a visible update.
        window._on_frame({"seq": 3, "width": 320, "height": 200, "capture_width": 320, "capture_height": 200, "stale": True}, jpeg)
        assert window.fps_label.text() == "帧率 3.0 · 新画面 3.0 fps"
        # An unchanged picture is a delivered frame but not a new picture.
        window._on_frame(
            {"seq": 4, "width": 320, "height": 200, "capture_width": 320, "capture_height": 200, "stale": False, "unchanged": True},
            jpeg,
        )
        assert window.fps_label.text() == "帧率 4.0 · 新画面 3.0 fps"
        # The info labels keep a fixed width whatever they show, so nothing shifts.
        widths = {window.fps_label.width(), window.stale_label.width(), window.degraded_label.width()}
        window._on_frame({"seq": 5, "width": 320, "height": 200, "capture_width": 320, "capture_height": 200, "stale": False}, jpeg)
        assert widths == {window.fps_label.width(), window.stale_label.width(), window.degraded_label.width()}
        assert window.stale_label.text() == ""
        assert window.degraded_label.text() == ""
        assert window.stale_label.isHidden() and window.degraded_label.isHidden()

        pending = {"id": 7, "reason": "整理标签页", "remaining_seconds": 20, "auto_approve": True}
        window._on_state(_status("user", pending=pending))
        assert not window.allow_btn.isHidden() and not window.deny_btn.isHidden()
        assert window.allow_btn.text() == "允许"
        assert "整理标签页" in window.status_label.text()
        assert "20s" in window.status_label.text()
        window._update_tray_menu()
        assert window.tray_allow_action.isVisible() and window.tray_deny_action.isVisible()
        assert "整理标签页" in window.status_label.toolTip()

        window._on_state(_status("ai"))
        assert not window.takeover_btn.isHidden()
        assert window.allow_btn.isHidden() and window.deny_btn.isHidden()
        assert window.status_label.text() == "AI 控制中"
        assert window.video._user_control is False and window.video._show_ai_pointer is True
        window._update_tray_menu()
        assert window.tray_takeover_action.isVisible()
        assert window.tray_takeover_action.text() == "接管控制"

        window._on_state(_status("user"))
        assert window.video._user_control is True and window.video._show_ai_pointer is False
    finally:
        window._finish_quit()


def test_shared_window_buttons_status_and_single_window_source() -> None:
    window = _make_window(debug=False)
    try:
        pending = {
            "id": 3,
            "title": "微信",
            "exe": "Weixin.exe",
            "pid": 1234,
            "scope": "interact",
            "reason": "整理未读消息",
            "remaining_seconds": 8.2,
            "auto_approve": True,
        }
        status = _status("user", state="running")
        status["shared"] = {"pending_request": pending, "sessions": []}
        window._on_state(status)
        assert not window.share_allow_btn.isHidden() and not window.share_deny_btn.isHidden()
        assert window.share_revoke_btn.isHidden()
        assert "AI 申请共享窗口" in window.status_label.text()
        assert "微信" in window.status_label.text()
        assert "后台输入" in window.status_label.text()
        assert "9s 后自动允许" in window.status_label.text()
        assert "整理未读消息" in window.status_label.toolTip()
        assert "倒计时" in window.status_label.toolTip()

        active = _status("user", state="running")
        active["shared"] = {
            "pending_request": None,
            "sessions": [{"share_id": "s1", "title": "微信", "exe": "Weixin.exe", "scope": "interact", "state": "yielded", "state_reason": "target_foreground"}],
        }
        window._on_state(active)
        assert window.share_allow_btn.isHidden() and window.share_deny_btn.isHidden()
        assert not window.share_revoke_btn.isHidden()
        assert "微信" in window.share_revoke_btn.toolTip()
        # All pictures live in the main window: no separate shared preview window.
        assert not hasattr(window, "shared_preview_btn")
        assert not hasattr(window, "_shared_preview_window")
        # The route dropdown is always visible with exactly three fixed entries.
        assert not window.source_label.isHidden() and not window.source_combo.isHidden()
        assert [window.source_combo.itemText(i) for i in range(window.source_combo.count())] == ["隔离桌面", "共享桌面", "虚拟桌面VDD"]
        assert [window.source_combo.itemData(i) for i in range(window.source_combo.count())] == ["isolated", "shared", "vdd"]
        # The user was already on isolated: adding a shared window must not steal the view.
        assert window._route == "isolated"
        assert window._shared_window_id == "s1"
        assert window._available_routes == {"isolated": True, "shared": True, "vdd": False}

        # Manual switch to 共享桌面: the window dropdown lists the shared session and shows it.
        window._on_source_activated(1)
        assert window._route == "shared"
        assert window._shared_window_id == "s1"
        assert "共享桌面：共享中 1" in window.status_label.text()
        assert "AI 已让位" in window.status_label.text()
        assert not window.window_label.isHidden() and not window.window_combo.isHidden()
        assert window.window_combo.isEnabled()
        assert window.window_combo.count() == 1
        assert window.window_combo.itemData(0) == "s1"
        assert "共享 1 · 微信" in window.window_combo.itemText(0)
        viewer_messages = []
        while not window.client._out.empty():
            viewer_messages.append(window.client._out.get_nowait())
        assert any(m.get("type") == "viewer" and m.get("route") == "shared" and m.get("share_id") == "s1" for m in viewer_messages)
        assert window.video._user_control is False and window.video._show_ai_pointer is True

        jpeg = _jpeg_bytes(320, 200)
        meta = {
            "source": "shared",
            "share_id": "s1",
            "seq": 1,
            "title": "微信",
            "scope": "interact",
            "state": "yielded",
            "state_reason": "target_foreground",
            "origin_x": 100,
            "origin_y": 50,
            "capture_width": 420,
            "capture_height": 300,
            "width": 420,
            "height": 300,
            "pointer": {"visible": True, "x": 200, "y": 120, "press_seq": 1, "press_ts": time.time()},
            "stale": False,
        }
        window._on_frame(meta, jpeg)
        deadline = time.monotonic() + 2.0
        while (window.video._pixmap is None or window.video._pixmap.isNull()) and time.monotonic() < deadline:
            _app().processEvents()
            time.sleep(0.01)
        assert window.video._pixmap is not None and not window.video._pixmap.isNull()
        assert window.video._meta.get("share_id") == "s1"
        assert window.video._pointer.get("visible") is True
        assert "帧率 1.0 · 新画面 1.0 fps" == window.fps_label.text()
        # A desktop frame must not overwrite the active shared source stats/picture.
        window._on_frame(
            {"source": "desktop", "seq": 9, "width": 320, "height": 200, "capture_width": 320, "capture_height": 200, "stale": False},
            jpeg,
        )
        assert window.video._meta.get("share_id") == "s1"
        # Switching routes is manual and read-only mode toggles per route.
        window._on_source_activated(0)
        assert window._route == "isolated"
        assert window.video._user_control is True and window.video._show_ai_pointer is False
        window._on_source_activated(1)
        assert window._route == "shared"
        assert window.video._user_control is False and window.video._show_ai_pointer is True
        # A yielded status update updates the route tooltip.
        window._on_state(active)
        assert "target_foreground" in window.source_combo.toolTip()
        # Revoking all shares falls back to the still-available isolated route; the
        # selector itself stays visible with the three fixed entries.
        window._on_state(_status("user", state="running"))
        assert window.share_revoke_btn.isHidden()
        assert not window.source_combo.isHidden() and not window.source_label.isHidden()
        assert window._route == "isolated"
        assert window._available_routes["shared"] is False
        assert "共享中" not in window.status_label.text()
    finally:
        window._finish_quit()


def test_shared_occluded_frame_shows_no_stale_warning() -> None:
    window = _make_window(debug=False)
    try:
        status = _status("user", state="idle")
        status["shared"] = {
            "pending_request": None,
            "sessions": [
                {"share_id": "s1", "title": "Edge", "exe": "msedge.exe", "scope": "interact", "state": "active", "state_reason": ""}
            ],
        }
        window._on_state(status)
        assert window._route == "shared"
        assert window._shared_window_id == "s1"
        jpeg = _jpeg_bytes(320, 200)
        frame = {
            "source": "shared",
            "share_id": "s1",
            "seq": 1,
            "title": "Edge",
            "scope": "interact",
            "state": "active",
            "origin_x": 0,
            "origin_y": 0,
            "width": 320,
            "height": 200,
            "capture_width": 320,
            "capture_height": 200,
            "pointer": {},
            "stale": False,
            "occluded": True,
        }
        window._on_frame(frame, jpeg)
        assert "被其他窗口遮挡" in window.source_combo.toolTip()
        assert "未实时刷新" not in window.source_combo.toolTip()
        assert "抗遮挡" not in window.source_combo.toolTip()
        assert window.degraded_label.text() == ""
        assert window.degraded_label.isHidden()
    finally:
        window._finish_quit()


def test_new_share_request_shows_monitor_once_per_request(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        shown: list[str] = []
        monkeypatch.setattr(window, "show_monitor", lambda: shown.append("show"))
        pending = {"id": 3, "title": "微信", "exe": "Weixin.exe", "pid": 1234, "scope": "interact", "remaining_seconds": 9.0}
        status = _status("user", state="running")
        status["shared"] = {"pending_request": pending, "sessions": []}
        window._on_state(status)
        assert shown == ["show"]
        # Repeated state broadcasts for the same request must not re-focus every tick.
        window._on_state(status)
        assert shown == ["show"]
        pending2 = dict(pending, id=4)
        status["shared"] = {"pending_request": pending2, "sessions": []}
        window._on_state(status)
        assert shown == ["show", "show"]
    finally:
        window._finish_quit()


def test_fps_cap_combo_presets_and_control(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))
        status = _status("user", state="running")
        status["settings"]["preview_fps"] = 10
        status["preview"]["fps_target"] = 10.0
        window._on_state(status)
        assert [window.fps_combo.itemData(i) for i in range(window.fps_combo.count())] == [30.0, 10.0, 5.0]
        assert window.fps_combo.currentData() == 10.0
        window.fps_combo.setCurrentIndex(0)
        assert posted == [("set_preview_fps", {"fps": 30.0, "timeout": 8.0})]
        assert window._fps_cap == 30.0
        window._on_state(dict(status, preview={"resolution": "1080p", "fps_target": 30.0, "fps_actual": 5.0}))
        assert window.fps_combo.currentData() == 30.0
        assert [action.text() for action in window.fps_menu.actions()] == ["30 fps", "10 fps", "5 fps"]
    finally:
        window._finish_quit()


def test_tray_exit_closes_virtual_desktop_when_running(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        close_calls: list[str] = []
        finish_calls: list[str] = []
        monkeypatch.setattr(window, "_on_close_desktop", lambda: close_calls.append("close"))
        monkeypatch.setattr(window, "_finish_quit", lambda: finish_calls.append("finish"))
        # Exit lives only in the tray; the toolbar must not carry an exit/close button.
        assert not hasattr(window, "close_btn")
        labels = [action.text() for action in window.tray_menu.actions() if not action.isSeparator()]
        assert labels.count("退出") == 1
        assert "关闭虚拟桌面" not in labels
        assert "退出监控窗口" not in labels

        window._on_state(_status("user", state="running"))
        window.tray_exit_action.trigger()
        assert close_calls == ["close"]
        assert finish_calls == []

        window._status = {"state": "stopped"}
        window.tray_exit_action.trigger()
        assert close_calls == ["close"]
        assert finish_calls == ["finish"]
    finally:
        MonitorWindow._finish_quit(window)


def test_tray_exit_when_idle_without_shares_quits_directly(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        close_calls: list[str] = []
        finish_calls: list[str] = []
        monkeypatch.setattr(window, "_on_close_desktop", lambda: close_calls.append("close"))
        monkeypatch.setattr(window, "_finish_quit", lambda: finish_calls.append("finish"))
        window._on_state(_status("user", state="idle"))
        assert window._shared_sessions == []
        assert window._shared_pending is None
        window.tray_exit_action.trigger()
        assert close_calls == []
        assert finish_calls == ["finish"]
    finally:
        MonitorWindow._finish_quit(window)


def test_tray_exit_when_idle_with_shared_sessions_confirms_and_stops(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        status = _status("user", state="idle")
        status["shared"] = {
            "pending_request": None,
            "sessions": [{"share_id": "s1", "title": "Edge", "exe": "msedge.exe", "state": "active", "scope": "interact"}],
        }
        window._on_state(status)
        assert window._shared_sessions
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))
        seen: dict = {}

        def _click_confirm() -> None:
            box = QApplication.activeModalWidget()
            seen["box"] = box
            if isinstance(box, QMessageBox):
                seen["parent_none"] = box.parent() is None
                seen["topmost"] = bool(box.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
                for button in box.buttons():
                    if box.buttonRole(button) == QMessageBox.ButtonRole.DestructiveRole:
                        button.click()
                        return

        QTimer.singleShot(50, _click_confirm)
        window.tray_exit_action.trigger()
        assert isinstance(seen.get("box"), QMessageBox)
        assert seen["parent_none"] is True
        assert seen["topmost"] is True
        assert posted and posted[0][0] == "stop"
        assert window._exit_in_progress is True

        # Re-entry while the stop is in flight must not open a second dialog or post again.
        window._on_close_desktop()
        assert len(posted) == 1

        # A failed stop clears the guard so the user can retry from the tray.
        window._on_action_result("stop", False, {"error": "stop failed"})
        assert window._exit_in_progress is False
    finally:
        MonitorWindow._finish_quit(window)


def test_tray_exit_when_idle_with_pending_share_confirms_and_stops(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        status = _status("user", state="idle")
        status["shared"] = {
            "pending_request": {"id": 9, "title": "Edge", "exe": "msedge.exe", "pid": 4321, "scope": "interact", "remaining_seconds": 8.0},
            "sessions": [],
        }
        window._on_state(status)
        assert window._shared_pending is not None
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))

        def _click_confirm() -> None:
            box = QApplication.activeModalWidget()
            if isinstance(box, QMessageBox):
                for button in box.buttons():
                    if box.buttonRole(button) == QMessageBox.ButtonRole.DestructiveRole:
                        button.click()
                        return

        QTimer.singleShot(50, _click_confirm)
        window.tray_exit_action.trigger()
        assert posted and posted[0][0] == "stop"
    finally:
        window._finish_quit()


def test_close_window_only_hides_to_tray_and_can_be_restored(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        window._on_state(_status("user", state="running"))
        posted: list[str] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append(action))
        window.show()
        _app().processEvents()
        assert window.isVisible()

        # Window X: hide only. It must never stop the virtual desktop or quit the monitor.
        window.close()
        _app().processEvents()
        assert window.isHidden()
        assert window._quitting is False
        assert "stop" not in posted
        assert window.tray_exit_action.isEnabled()
        assert window._viewer_active is False

        # Tray activation / "打开监控窗口" restores the same running monitor window.
        window.show_monitor()
        _app().processEvents()
        assert window.isVisible()
        assert window._quitting is False
        assert "stop" not in posted
        assert window._viewer_active is True
    finally:
        window._finish_quit()


def test_tray_exit_confirmation_dialog_is_top_level_when_window_hidden(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        window._on_state(_status("user", state="running"))
        window.show()
        _app().processEvents()
        window.close()
        _app().processEvents()
        assert window.isHidden()
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))
        seen: dict = {}

        def _click_confirm() -> None:
            box = QApplication.activeModalWidget()
            seen["box"] = box
            if isinstance(box, QMessageBox):
                seen["parent_none"] = box.parent() is None
                seen["topmost"] = bool(box.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
                for button in box.buttons():
                    if box.buttonRole(button) == QMessageBox.ButtonRole.DestructiveRole:
                        button.click()
                        return

        QTimer.singleShot(50, _click_confirm)
        window._on_close_desktop()
        assert isinstance(seen.get("box"), QMessageBox)
        assert seen["parent_none"] is True
        assert seen["topmost"] is True
        assert posted and posted[0][0] == "stop"
    finally:
        window._finish_quit()


def test_exit_confirmation_is_always_parentless_topmost_even_when_window_visible(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        window._on_state(_status("user", state="running"))
        window.show()
        _app().processEvents()
        assert window.isVisible()
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))
        seen: dict = {}

        def _click_confirm() -> None:
            box = QApplication.activeModalWidget()
            seen["box"] = box
            if isinstance(box, QMessageBox):
                seen["parent_none"] = box.parent() is None
                seen["topmost"] = bool(box.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
                seen["text"] = box.text()
                for button in box.buttons():
                    if box.buttonRole(button) == QMessageBox.ButtonRole.DestructiveRole:
                        button.click()
                        return

        QTimer.singleShot(50, _click_confirm)
        window._on_close_desktop()
        assert isinstance(seen.get("box"), QMessageBox)
        assert seen["parent_none"] is True
        assert seen["topmost"] is True
        assert "共享" in str(seen.get("text") or "") and "还原" in str(seen.get("text") or "")
        assert posted and posted[0][0] == "stop"
    finally:
        window._finish_quit()


def test_video_widget_emits_drag_and_keyboard_input() -> None:
    _app()
    from windows_mcp_isolated.monitor.app import VideoWidget

    widget = VideoWidget()
    widget.resize(640, 360)
    widget.set_control_state(user_control=True, show_ai_pointer=False)
    messages: list[dict] = []
    widget.input_message.connect(messages.append)
    left = Qt.MouseButton.LeftButton
    widget.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(100, 100), left, left, Qt.KeyboardModifier.NoModifier))
    widget.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, QPointF(180, 140), Qt.MouseButton.NoButton, left, Qt.KeyboardModifier.NoModifier))
    widget.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(200, 160), left, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    pointer = [m for m in messages if m.get("action") == "pointer"]
    assert [m["event"] for m in pointer] == ["down", "move", "up"]
    assert pointer[1]["buttons"] == 1

    messages.clear()
    widget.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier, "a"))
    widget.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Backspace, Qt.KeyboardModifier.NoModifier))
    ime = QInputMethodEvent()
    ime.setCommitString("中")
    widget.inputMethodEvent(ime)
    assert messages[0] == {"type": "input", "action": "text", "text": "a"}
    assert messages[1]["action"] == "key" and messages[1]["event"] == "down" and messages[1]["key"] == "Backspace"
    assert messages[2] == {"type": "input", "action": "text", "text": "中"}
    widget.deleteLater()


def test_toolbar_keeps_status_and_approval_stable_when_fps_digits_change() -> None:
    window = _make_window(debug=False)
    try:
        pending = {"id": 7, "reason": "整理标签页", "remaining_seconds": 20, "auto_approve": True}
        window._on_state(_status("user", pending=pending))
        window.show()
        # Keep all toolbar widgets visible together so their laid-out positions are comparable.
        window.takeover_btn.setVisible(True)
        _app().processEvents()
        # Status and approval are back on the left; FPS info is on the right, after the
        # window selector and before the takeover/close controls.
        assert window.status_label.x() < window.allow_btn.x() < window.deny_btn.x()
        assert window.deny_btn.x() < window.fps_label.x()
        assert window.window_combo.x() < window.fps_label.x() < window.takeover_btn.x()
        widths = {
            "fps": window.fps_label.width(),
            "stale": window.stale_label.width(),
            "degraded": window.degraded_label.width(),
        }
        anchors = {
            "status": window.status_label.x(),
            "allow": window.allow_btn.x(),
            "deny": window.deny_btn.x(),
            "takeover": window.takeover_btn.x(),
        }
        for text in (
            "帧率 1.0 · 新画面 1.0 fps",
            "帧率 10.0 · 新画面 10.0 fps",
            "帧率 100.0 · 新画面 100.0 fps",
            "帧率 -- · 新画面 --",
        ):
            window.fps_label.setText(text)
            _app().processEvents()
            assert window.status_label.x() == anchors["status"]
            assert window.allow_btn.x() == anchors["allow"]
            assert window.deny_btn.x() == anchors["deny"]
            assert window.takeover_btn.x() == anchors["takeover"]
            assert window.fps_label.width() == widths["fps"]
            assert window.stale_label.width() == widths["stale"]
            assert window.degraded_label.width() == widths["degraded"]

        # Worst case: long pending status plus stale and degraded hints. The status label
        # gives up space (and elides) instead of overlapping fixed-width toolbar controls.
        window.stale_label.setText("画面未更新 12s")
        window.stale_label.setVisible(True)
        window.degraded_label.setText("降级 1 窗口")
        window.degraded_label.setVisible(True)
        for _ in range(3):
            _app().processEvents()
        ordered = [
            window.dot,
            window.status_label,
            window.allow_btn,
            window.deny_btn,
            window.window_combo,
            window.fps_label,
            window.stale_label,
            window.degraded_label,
            window.takeover_btn,
            window.fps_combo,
            window.resolution_combo,
        ]
        previous_right = -1
        for widget in ordered:
            assert widget.isVisible()
            assert widget.x() > previous_right
            previous_right = widget.geometry().right()
    finally:
        window._finish_quit()


def test_debug_panel_exists_only_when_enabled_and_starts_hidden() -> None:
    window = _make_window(debug=True)
    try:
        assert window.diag_btn is not None
        assert window.diag_btn.isChecked() is False
        assert window.video._diag_label.isHidden()
        window.diag_btn.setChecked(True)
        assert not window.video._diag_label.isHidden()
        window._on_state(_status("user"))
        window._on_frame(
            {
                "seq": 5,
                "fps_actual": 10.0,
                "width": 1728,
                "height": 1080,
                "stale": False,
                "timings_ms": {"total": 30.0},
                "pointer": {"x": 10, "y": 20},
            },
            _jpeg_bytes(320, 200),
        )
        assert "seq=5" in window.video._diag_label.text()
        assert "1728x1080" in window.video._diag_label.text()
    finally:
        window._finish_quit()


def _jpeg_bytes(width: int, height: int, color: tuple[int, int, int] = (20, 40, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_video_widget_draws_ai_pointer_overlay_and_hides_it_for_user() -> None:
    _app()
    from windows_mcp_isolated.monitor.app import VideoWidget

    widget = VideoWidget()
    widget.resize(864, 540)
    meta = {
        "width": 1728,
        "height": 1080,
        "capture_width": 2560,
        "capture_height": 1600,
        "origin_x": 0,
        "origin_y": 0,
        "pointer": {"visible": True, "x": 1280, "y": 800, "press_seq": 1, "press_ts": time.time()},
    }
    widget.set_control_state(user_control=False, show_ai_pointer=True)
    widget.set_frame(meta, _jpeg_bytes(1728, 1080))
    image = widget.grab().toImage()
    amber = 0
    for y in range(265, 305):
        for x in range(425, 465):
            color: QColor = image.pixelColor(x, y)
            if color.red() > 200 and color.green() > 140 and color.blue() < 160:
                amber += 1
    assert amber > 10, "AI pointer overlay (amber arrow/ripple) was not painted"

    widget.set_control_state(user_control=True, show_ai_pointer=False)
    image2 = widget.grab().toImage()
    amber2 = 0
    for y in range(265, 305):
        for x in range(425, 465):
            color = image2.pixelColor(x, y)
            if color.red() > 200 and color.green() > 140 and color.blue() < 160:
                amber2 += 1
    assert amber2 == 0, "AI pointer must be hidden while the user holds control"
    widget.deleteLater()


def test_degraded_windows_are_marked_in_toolbar_and_picture() -> None:
    window = _make_window(debug=False)
    try:
        window._on_state(_status("user"))
        jpeg = _jpeg_bytes(320, 200)
        meta = {
            "seq": 1,
            "width": 320,
            "height": 200,
            "capture_width": 2560,
            "capture_height": 1600,
            "origin_x": 0,
            "origin_y": 0,
            "stale": False,
            "windows": [
                {"hwnd": 11, "title": "browser", "class_name": "Chrome_WidgetWin_1", "rect": {"left": 0, "top": 0, "right": 1280, "bottom": 800}},
                {"hwnd": 22, "title": "other", "class_name": "TestWnd", "rect": {"left": 1280, "top": 0, "right": 2560, "bottom": 800}},
            ],
            "degraded_windows": [{"hwnd": 22, "title": "other", "reason": "capture_failed:printwindow_failed"}],
        }
        window._on_frame(meta, jpeg)
        assert window.degraded_label.text() == "降级 1 窗口"
        assert window.video._degraded_rects == [(0.5, 0.0, 1.0, 0.5)]

        meta["seq"] = 2
        meta["degraded_windows"] = []
        window._on_frame(meta, jpeg)
        assert window.degraded_label.text() == ""
        assert window.video._degraded_rects == []
    finally:
        window._finish_quit()


def test_preview_server_spawns_monitor_once_per_session(monkeypatch, tmp_path) -> None:
    launched: list[tuple[list[str], dict]] = []

    class FakeProc:
        def __init__(self) -> None:
            self.pid = 4242

        def poll(self):
            return None

        def terminate(self) -> None:
            pass

    def fake_popen(cmd, **kwargs):
        launched.append((list(cmd), dict(kwargs)))
        return FakeProc()

    monkeypatch.setattr("windows_mcp_isolated.preview.server.subprocess.Popen", fake_popen)
    settings = Settings(preview=True, monitor=True, runtime_dir=tmp_path / "runtime", preview_max_width=0)
    session = IsolationSession(settings)

    class FakeLifecycle:
        managed = True
        lifecycle_mode = "monitor"

        def __init__(self) -> None:
            self._last_error = ""
            self.calls: list[tuple] = []

        def ensure_state(self, running, visible=None, *, force=False):
            self.calls.append(("ensure", bool(running), visible))
            return {"ok": True, "attached": bool(running), "lifecycle_mode": "monitor"}

        def reconcile_startup(self):
            self.calls.append(("reconcile",))
            return {"attached": False}

        def status(self):
            attached = bool(self.calls and self.calls[-1][0] == "ensure" and self.calls[-1][1])
            return {"attached": attached, "lifecycle_mode": "monitor", "last_error": ""}

    fake_lifecycle = FakeLifecycle()
    session.display_lifecycle = fake_lifecycle  # type: ignore[assignment]
    preview = PreviewServer(session, settings)
    preview._ensure_monitor({"state": "starting", "session_id": "sid1"})
    assert launched == []
    assert fake_lifecycle.calls == []
    preview._ensure_monitor({"state": "running", "session_id": "sid1"})
    assert len(launched) == 1
    # VDD is attached only after the monitor process has been launched.
    assert ("ensure", True, True) in fake_lifecycle.calls
    cmd, kwargs = launched[0]
    assert cmd[1:] == ["-m", "windows_mcp_isolated.monitor"]
    pythonw = Path(sys.executable).resolve().with_name("pythonw.exe")
    if pythonw.is_file():
        assert Path(cmd[0]).name.lower() == "pythonw.exe"
        assert kwargs["creationflags"] & getattr(__import__("subprocess"), "DETACHED_PROCESS", 0)
    else:
        assert kwargs["creationflags"] & getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0)
    assert kwargs["env"]["WMIS_MONITOR_PORT"] == str(preview.port)
    assert kwargs["env"]["WMIS_MONITOR_TOKEN"] == preview.token
    assert kwargs["stdin"] is not None and kwargs["stdout"] is not None and kwargs["stderr"] is not None
    # Repeated state broadcasts for the same running session must not spawn duplicates.
    preview._ensure_monitor({"state": "running", "session_id": "sid1"})
    assert len(launched) == 1
    # A new session after stop gets a fresh monitor; stopping first detaches the VDD.
    preview._ensure_monitor({"state": "stopped", "session_id": "sid1"})
    assert ("ensure", False, None) in fake_lifecycle.calls or ("ensure", False, True) in fake_lifecycle.calls
    assert preview._vdd_monitor_running is False
    preview._ensure_monitor({"state": "running", "session_id": "sid2"})
    assert len(launched) == 2
    assert fake_lifecycle.calls[-1][1] is True

    disabled = PreviewServer(IsolationSession(Settings(preview=True, monitor=False, runtime_dir=tmp_path / "r2")), Settings(preview=True, monitor=False, runtime_dir=tmp_path / "r2"))
    disabled._ensure_monitor({"state": "running", "session_id": "sid3"})
    assert len(launched) == 2

    # A closed/exited monitor process is relaunched on demand (e.g. a new share request)
    # even while the same session is still running.
    class DeadProc:
        pid = 5151

        def poll(self):
            return 1

        def terminate(self) -> None:
            pass

    preview._monitor_proc = DeadProc()  # type: ignore[assignment]
    preview._ensure_monitor(
        {"state": "running", "session_id": "sid2", "shared": {"pending_request": {"id": 9}}}
    )
    assert len(launched) == 3


def test_preview_server_launches_monitor_for_vdd_request_while_stopped(monkeypatch, tmp_path) -> None:
    launched: list[list[str]] = []

    class FakeProc:
        pid = 4343

        def poll(self):
            return None

        def terminate(self) -> None:
            self.terminated = True

    def fake_popen(cmd, **kwargs):
        launched.append(list(cmd))
        return FakeProc()

    monkeypatch.setattr("windows_mcp_isolated.preview.server.subprocess.Popen", fake_popen)
    settings = Settings(preview=True, monitor=True, runtime_dir=tmp_path / "runtime", preview_max_width=0)
    session = IsolationSession(settings)

    class FakeLifecycle:
        managed = True
        lifecycle_mode = "monitor"

        def __init__(self) -> None:
            self._last_error = ""
            self.calls: list[tuple] = []

        def ensure_state(self, running, visible=None, *, force=False):
            self.calls.append(("ensure", bool(running), visible))
            return {"ok": True, "attached": bool(running), "lifecycle_mode": "monitor"}

        def reconcile_startup(self):
            return {"attached": False}

        def status(self):
            attached = bool(self.calls and self.calls[-1][0] == "ensure" and self.calls[-1][1])
            return {"attached": attached, "lifecycle_mode": "monitor", "last_error": ""}

    fake_lifecycle = FakeLifecycle()
    session.display_lifecycle = fake_lifecycle  # type: ignore[assignment]
    released: list[bool] = []
    monkeypatch.setattr(session, "on_monitor_exited", lambda: released.append(True))
    preview = PreviewServer(session, settings)
    stopped_status = {
        "state": "stopped",
        "session_id": None,
        "shared": {},
        "virtual_desktop": {"pending_request": {"id": 1, "kind": "virtual_desktop"}, "approval": None, "sessions": []},
    }
    preview._ensure_monitor(stopped_status)
    assert len(launched) == 1, "a stopped hidden desktop must still launch the monitor for a pending VDD request"
    assert preview._monitor_sid == "shared"
    assert preview._vdd_monitor_running is True
    assert ("ensure", True, True) in fake_lifecycle.calls
    assert released == []
    # Repeated state broadcast for the same pending request must not spawn another monitor.
    preview._ensure_monitor(stopped_status)
    assert len(launched) == 1
    # Once the pending request is gone, the stopped state terminates the monitor and detaches VDD.
    preview._ensure_monitor({"state": "stopped", "session_id": None, "shared": {}, "virtual_desktop": {"pending_request": None, "approval": None, "sessions": []}})
    assert preview._vdd_monitor_running is False
    assert released == [True]


def test_preview_server_keeps_monitor_alive_after_vdd_revoke_in_idle_state(monkeypatch, tmp_path) -> None:
    launched: list[object] = []

    class FakeProc:
        def __init__(self) -> None:
            self.pid = 4545
            self.terminated = False

        def poll(self):
            return 1 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True

    monkeypatch.setattr("windows_mcp_isolated.preview.server.subprocess.Popen", lambda cmd, **kw: launched.append(FakeProc()) or launched[-1])
    settings = Settings(preview=True, monitor=True, runtime_dir=tmp_path / "runtime", preview_max_width=0)
    session = IsolationSession(settings)

    class FakeLifecycle:
        managed = True
        lifecycle_mode = "monitor"

        def __init__(self) -> None:
            self._last_error = ""
            self.calls: list[tuple] = []

        def ensure_state(self, running, visible=None, *, force=False):
            self.calls.append(("ensure", bool(running), visible))
            return {"ok": True, "attached": bool(running), "lifecycle_mode": "monitor"}

        def reconcile_startup(self):
            return {"attached": False}

        def status(self):
            attached = bool(self.calls and self.calls[-1][0] == "ensure" and self.calls[-1][1])
            return {"attached": attached, "lifecycle_mode": "monitor", "last_error": ""}

    fake_lifecycle = FakeLifecycle()
    session.display_lifecycle = fake_lifecycle  # type: ignore[assignment]
    exited: list[bool] = []
    monkeypatch.setattr(session, "on_monitor_exited", lambda: exited.append(True))
    preview = PreviewServer(session, settings)
    pending = {"state": "idle", "session_id": None, "shared": {}, "virtual_desktop": {"pending_request": {"id": 1}, "approval": None, "sessions": []}}
    preview._ensure_monitor(pending)
    assert len(launched) == 1
    assert preview._vdd_monitor_running is True
    assert ("ensure", True, True) in fake_lifecycle.calls
    fake_lifecycle.calls.clear()
    # User clicks revoke in the monitor while the hidden desktop never started (idle):
    # the VDD display detaches, but the monitor window/tray stays available.
    revoked = {"state": "idle", "session_id": None, "shared": {}, "virtual_desktop": {"pending_request": None, "approval": {"state": "approved"}, "sessions": []}}
    preview._ensure_monitor(revoked)
    assert launched[0].terminated is False
    assert preview._vdd_monitor_running is True
    assert exited == []
    assert ("ensure", False, True) in fake_lifecycle.calls
    # A new VDD request in idle re-attaches the display without spawning a second monitor.
    fake_lifecycle.calls.clear()
    preview._ensure_monitor(pending)
    assert len(launched) == 1
    assert ("ensure", True, True) in fake_lifecycle.calls
    # Explicit stop still terminates the monitor (CLI shutdown / external stop).
    preview._ensure_monitor({"state": "stopped", "session_id": None, "shared": {}, "virtual_desktop": {"pending_request": None, "approval": None, "sessions": []}})
    assert launched[0].terminated is True
    assert exited == [True]


def test_preview_client_unwraps_frame_meta_before_emitting(monkeypatch) -> None:
    _app()
    import json
    import threading
    from windows_mcp_isolated.monitor import client as client_module

    messages = [
        json.dumps(
            {
                "type": "frame_meta",
                "meta": {
                    "seq": 9,
                    "width": 1728,
                    "height": 1080,
                    "capture_width": 2560,
                    "capture_height": 1600,
                    "stale": False,
                    "pointer": {"visible": True, "x": 586, "y": 234, "press_seq": 1},
                },
            }
        ),
        b"\xff\xd8fake-jpeg",
    ]

    class FakeWs:
        def __init__(self) -> None:
            self.sent: list[str] = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def send(self, data) -> None:
            self.sent.append(data)

        def recv(self, timeout=0.05):
            if messages:
                return messages.pop(0)
            raise TimeoutError

    monkeypatch.setattr(client_module, "ws_connect", lambda *a, **k: FakeWs())
    client = PreviewClient(1, "token")
    received: list[tuple[dict, bytes]] = []
    done = threading.Event()

    def _on_frame(meta: dict, data: bytes) -> None:
        received.append((meta, data))
        done.set()

    client.frame_received.connect(_on_frame)
    client.start()
    try:
        deadline = time.monotonic() + 3.0
        while not received and time.monotonic() < deadline:
            _app().processEvents()
            time.sleep(0.02)
        assert received, "frame was not emitted by preview client"
        meta, data = received[0]
        assert data == b"\xff\xd8fake-jpeg"
        assert meta["capture_width"] == 2560 and meta["pointer"]["x"] == 586
        assert "meta" not in meta
    finally:
        client.close()


def test_monitor_window_switcher_restores_minimized_window() -> None:
    window = _make_window(debug=False)
    try:
        window._on_state(_status("user"))
        jpeg = _jpeg_bytes(320, 200)
        windows = [
            {"hwnd": 11, "title": "上海海事大学", "minimized": False, "process_name": "msedge.exe"},
            {"hwnd": 22, "title": "百度一下", "minimized": True, "process_name": "msedge.exe"},
        ]
        window._on_frame(
            {"seq": 1, "width": 320, "height": 200, "capture_width": 320, "capture_height": 200, "stale": False, "windows": windows},
            jpeg,
        )
        assert window.window_combo.count() == 2
        assert window.window_combo.itemData(0) == 11
        assert "已最小化" in window.window_combo.itemText(1)
        assert window.window_combo.isEnabled()
        while not window.client._out.empty():
            window.client._out.get_nowait()
        window._on_window_activated(1)
        message = window.client._out.get_nowait()
        assert message == {"type": "input", "action": "window", "op": "activate", "hwnd": 22}

        window._on_state(_status("ai"))
        assert not window.window_combo.isEnabled()
    finally:
        window._finish_quit()

def test_share_allow_click_loading_and_failure_recovery(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))
        pending = {
            "id": 3,
            "title": "微信",
            "exe": "Weixin.exe",
            "pid": 1234,
            "scope": "interact",
            "remaining_seconds": 8.0,
        }
        status = _status("user", state="running")
        status["shared"] = {"pending_request": pending, "approval": None, "sessions": []}
        window._on_state(status)
        window._on_share_allow()
        assert posted == [("approve_share", {"request_id": 3, "source": "user_click", "timeout": 30.0})]
        assert window.share_allow_btn.isEnabled() is False
        assert window.share_deny_btn.isEnabled() is False
        assert "正在" in window.share_allow_btn.text()
        assert "正在" in window.status_label.text()
        # A second click while the request is in flight is ignored.
        window._on_share_allow()
        assert len(posted) == 1

        # HTTP timeout before the server acknowledged: buttons recover and an error is visible.
        window._on_action_result("approve_share", False, {"ok": False, "error": "timed out"})
        assert window.share_allow_btn.isEnabled() is True
        assert window.share_deny_btn.isEnabled() is True
        assert window.share_allow_btn.text() == "允许共享"
        assert not window.share_error_label.isHidden()
        assert "timed out" in window.share_error_label.text()
        assert window._share_action_pending is None

        # Retry: server acknowledges "approving" immediately; loading state stays until final.
        window._on_share_allow()
        approving = dict(pending)
        approving_status = _status("user", state="running")
        approving_status["shared"] = {
            "pending_request": None,
            "approval": {"approval_id": "a1", "request_id": 3, "source": "user_click", "state": "approving"},
            "sessions": [],
        }
        window._on_action_result(
            "approve_share",
            True,
            {"ok": True, "result": {"status": "approving", "approval": approving_status["shared"]["approval"]}, "status": approving_status},
        )
        assert window._share_action_pending is not None
        assert "正在共享" in window.status_label.text()

        # Server-side completion: session appears and loading clears. With the
        # isolated desktop idle, the available shared route becomes the fallback view.
        done = _status("user", state="idle")
        done["shared"] = {
            "pending_request": None,
            "approval": {"approval_id": "a1", "request_id": 3, "source": "user_click", "state": "approved", "duration_ms": 120.0, "error": ""},
            "sessions": [{"share_id": "s1", "title": "微信", "exe": "Weixin.exe", "scope": "interact", "state": "active", "approved_by": "user_click"}],
        }
        window._on_state(done)
        assert window._share_action_pending is None
        assert window._share_error == ""
        assert window.share_allow_btn.isHidden()
        assert window._route == "shared"
        assert window._shared_window_id == "s1"

        # Next request fails in the background (e.g. WGC failure) -> prominent error stays visible.
        pending2 = dict(pending, id=4)
        status2 = _status("user", state="running")
        status2["shared"] = {"pending_request": pending2, "approval": None, "sessions": []}
        window._on_state(status2)
        window._on_share_allow()
        failed = _status("user", state="running")
        failed["shared"] = {
            "pending_request": None,
            "approval": {"approval_id": "a2", "request_id": 4, "source": "user_click", "state": "failed", "error": "WGC monitor failed", "code": "VDD_UNAVAILABLE"},
            "sessions": [],
        }
        window._on_state(failed)
        assert window._share_action_pending is None
        assert not window.share_error_label.isHidden()
        assert "WGC monitor failed" in window.share_error_label.text()
        assert window.share_allow_btn.isHidden()
    finally:
        window._finish_quit()


def test_vdd_permission_request_buttons_loading_and_source(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))
        pending = {"id": 7, "kind": "virtual_desktop", "scope": "interact", "reason": "整屏观察", "remaining_seconds": 8.0, "title": "Edge"}
        status = _status("user", state="running")
        status["virtual_desktop"] = {"pending_request": pending, "approval": None, "sessions": []}
        window._on_state(status)
        assert not window.vdd_allow_btn.isHidden() and not window.vdd_deny_btn.isHidden()
        assert window.vdd_allow_btn.text() == "允许使用虚拟桌面"
        assert "AI 申请使用虚拟桌面" in window.status_label.text()
        assert "整屏共享" in window.status_label.text()
        assert window.share_allow_btn.isHidden()
        window._on_vdd_allow()
        assert posted == [("approve_vdd", {"request_id": 7, "source": "user_click", "timeout": 30.0})]
        assert window.vdd_allow_btn.isEnabled() is False
        assert "正在" in window.vdd_allow_btn.text()

        approving = _status("user", state="running")
        approving["virtual_desktop"] = {
            "pending_request": None,
            "approval": {"approval_id": "av1", "request_id": 7, "source": "user_click", "state": "approving"},
            "sessions": [],
        }
        window._on_action_result(
            "approve_vdd",
            True,
            {"ok": True, "result": {"status": "approving", "approval": approving["virtual_desktop"]["approval"]}, "status": approving},
        )
        assert window._vdd_action_pending is not None

        active = _status("user", state="idle")
        active["virtual_desktop"] = {
            "pending_request": None,
            "approval": {"approval_id": "av1", "request_id": 7, "source": "user_click", "state": "approved", "error": ""},
            "sessions": [
                {
                    "session_id": "vdd1",
                    "share_id": "vdd1",
                    "route": "shared-vdd",
                    "route_name": "虚拟桌面 (Route 3, VDD 整屏共享)",
                    "share_mode": "virtual-display",
                    "scope": "interact",
                    "state": "active",
                    "state_reason": "",
                    "capture_backend": "wgc-monitor",
                    "approved_by": "user_click",
                    "title": "",
                    "exe": "",
                }
            ],
        }
        window._on_state(active)
        assert window._vdd_action_pending is None
        assert window.vdd_allow_btn.isHidden()
        assert not window.vdd_revoke_btn.isHidden()
        assert window._route == "vdd"
        assert window._vdd_session_id == "vdd1"
        items = [window.source_combo.itemText(i) for i in range(window.source_combo.count())]
        assert items == ["隔离桌面", "共享桌面", "虚拟桌面VDD"]
        assert "路线 3" in window.source_combo.toolTip() and "整屏共享" in window.source_combo.toolTip()
        # In VDD mode the whole 窗口 label + dropdown is hidden.
        assert window.window_label.isHidden() and window.window_combo.isHidden()

        # attach_window permission is a separate migration confirmation with its own wording.
        attach = _status("user", state="running")
        attach["virtual_desktop"] = {
            "pending_request": {"id": 8, "kind": "attach_window", "scope": "interact", "title": "记事本", "exe": "notepad.exe", "pid": 55, "remaining_seconds": 7.0},
            "approval": None,
            "sessions": [],
        }
        window._on_state(attach)
        assert window.vdd_allow_btn.text() == "允许迁入窗口"
        assert "迁入虚拟桌面" in window.status_label.text()
        assert "还原" in window.status_label.toolTip()
    finally:
        window._finish_quit()


def test_stopped_desktop_does_not_quit_monitor_while_shared_or_vdd_work_remains(monkeypatch) -> None:
    """Regression: a VDD request made while the hidden desktop is stopped must not
    be cancelled because the freshly launched monitor auto-quit on state=stopped."""
    window = _make_window(debug=False)
    try:
        finishes: list[str] = []
        monkeypatch.setattr(window, "_finish_quit", lambda: finishes.append("quit"))

        def pump(seconds: float = 0.4) -> None:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                _app().processEvents()
                time.sleep(0.01)

        pending = {
            "id": 7,
            "kind": "virtual_desktop",
            "scope": "interact",
            "reason": "整屏观察",
            "remaining_seconds": 8.0,
        }
        stopped_pending = _status("user", state="stopped")
        stopped_pending["virtual_desktop"] = {"pending_request": pending, "approval": None, "sessions": []}
        window._on_state(stopped_pending)
        pump()
        assert finishes == [], "monitor quit while a VDD permission request was pending"
        assert window._vdd_pending is not None

        # In-flight approval and an active VDD session also keep the stopped-desktop monitor alive.
        approving = _status("user", state="stopped")
        approving["virtual_desktop"] = {
            "pending_request": None,
            "approval": {"approval_id": "av1", "request_id": 7, "source": "user_click", "state": "approving"},
            "sessions": [],
        }
        window._on_state(approving)
        pump()
        assert finishes == []

        active = _status("user", state="stopped")
        active["virtual_desktop"] = {
            "pending_request": None,
            "approval": {"approval_id": "av1", "request_id": 7, "source": "user_click", "state": "approved"},
            "sessions": [_vdd_session()],
        }
        window._on_state(active)
        pump()
        assert finishes == []

        shared = _status("user", state="stopped")
        shared["shared"] = {
            "pending_request": {"id": 3, "title": "Edge", "exe": "msedge.exe", "pid": 1, "scope": "interact", "remaining_seconds": 6.0},
            "sessions": [],
        }
        window._on_state(shared)
        pump()
        assert finishes == []

        # Only after all shared/VDD work ends may the stopped monitor auto-quit.
        done = _status("user", state="stopped")
        done["virtual_desktop"] = {"pending_request": None, "approval": None, "sessions": []}
        done["shared"] = {"pending_request": None, "approval": None, "sessions": []}
        window._on_state(done)
        pump()
        assert finishes == ["quit"]
    finally:
        MonitorWindow._finish_quit(window)


def _vdd_session(session_id: str = "vdd1", **overrides) -> dict:
    data = {
        "session_id": session_id,
        "share_id": session_id,
        "route": "shared-vdd",
        "route_name": "虚拟桌面 (Route 3, VDD 整屏共享)",
        "share_mode": "virtual-display",
        "scope": "interact",
        "state": "active",
        "state_reason": "",
        "capture_backend": "wgc-monitor",
        "approved_by": "user_click",
        "title": "",
        "exe": "",
        "created_at": 1.0,
        "last_action_at": None,
    }
    data.update(overrides)
    return data


def _shared_session(share_id: str, title: str, **overrides) -> dict:
    data = {
        "share_id": share_id,
        "title": title,
        "exe": "app.exe",
        "pid": 1000,
        "scope": "interact",
        "state": "active",
        "state_reason": "",
        "route": "shared-desktop",
        "share_mode": "window",
        "capture_backend": "printwindow",
        "created_at": 1.0,
        "last_action_at": None,
    }
    data.update(overrides)
    return data


def _route_items(window: MonitorWindow) -> list[tuple[str, str, bool]]:
    return [
        (window.source_combo.itemText(i), str(window.source_combo.itemData(i)), bool(window._source_model.item(i).isEnabled()))
        for i in range(window.source_combo.count())
    ]


def test_route_dropdown_is_always_three_fixed_items_with_disabled_unavailable_routes() -> None:
    window = _make_window(debug=False)
    try:
        # Even before any state arrives, the dropdown has exactly the three fixed entries.
        assert window.source_combo.count() == 3
        assert _route_items(window) == [
            ("隔离桌面", "isolated", False),
            ("共享桌面", "shared", False),
            ("虚拟桌面VDD", "vdd", False),
        ]
        assert not window.source_label.isHidden() and not window.source_combo.isHidden()
        assert window.source_combo.isEnabled() is False
        assert window.window_label.isHidden() and window.window_combo.isHidden()

        # No usable route: neutral state, never a misleading "starting virtual desktop".
        window._on_state(_status("user", state="idle"))
        assert window._route is None
        assert window.status_label.text() == "隔离桌面未启动"
        assert "正在启动虚拟桌面" not in window.status_label.text()
        assert window.video._placeholder == "暂无可用画面"
        assert window.window_label.isHidden() and window.window_combo.isHidden()
        assert all(not enabled for _text, _data, enabled in _route_items(window))

        # Only the isolated desktop is running: only 隔离桌面 is enabled.
        window._on_state(_status("user", state="running"))
        assert window._route == "isolated"
        assert _route_items(window) == [
            ("隔离桌面", "isolated", True),
            ("共享桌面", "shared", False),
            ("虚拟桌面VDD", "vdd", False),
        ]
        assert "你在控制" in window.status_label.text()
        assert not window.window_label.isHidden() and not window.window_combo.isHidden()
        # No hidden-desktop windows yet: placeholder entry, disabled dropdown.
        assert window.window_combo.count() == 1
        assert window.window_combo.itemText(0) == "暂无窗口"
        assert window.window_combo.isEnabled() is False
        # Selecting a disabled route is ignored.
        window._on_source_activated(2)
        assert window._route == "isolated"
        assert window.video._placeholder == "等待隔离桌面画面…"
    finally:
        window._finish_quit()


def test_vdd_only_state_shows_vdd_status_hides_window_controls_and_renders_frame() -> None:
    window = _make_window(debug=False)
    try:
        status = _status("user", state="idle")
        status["virtual_desktop"] = {"pending_request": None, "approval": None, "sessions": [_vdd_session()]}
        window._on_state(status)
        assert window._route == "vdd"
        assert window._available_routes == {"isolated": False, "shared": False, "vdd": True}
        assert _route_items(window) == [
            ("隔离桌面", "isolated", False),
            ("共享桌面", "shared", False),
            ("虚拟桌面VDD", "vdd", True),
        ]
        assert "正在启动虚拟桌面" not in window.status_label.text()
        assert "正在启动隔离桌面" not in window.status_label.text()
        assert window.status_label.text().startswith("虚拟桌面VDD：共享中 1")
        assert "等待画面" in window.status_label.text()
        # VDD mode hides the entire 窗口 label + dropdown.
        assert window.window_label.isHidden() and window.window_combo.isHidden()
        assert window.video._placeholder == "等待虚拟桌面VDD画面…"
        assert window.vdd_revoke_btn.isVisible() is False or not window.vdd_revoke_btn.isHidden()

        # A route 3 whole-display frame is classified as VDD, rendered and counted.
        jpeg = _jpeg_bytes(320, 200, (12, 34, 56))
        meta = {
            "source": "shared",
            "route": "shared-vdd",
            "share_id": "vdd1",
            "session_id": "vdd1",
            "share_mode": "virtual-display",
            "seq": 1,
            "title": "虚拟桌面（整屏共享）",
            "scope": "interact",
            "state": "active",
            "origin_x": 2560,
            "origin_y": 0,
            "capture_width": 320,
            "capture_height": 200,
            "width": 320,
            "height": 200,
            "pointer": {"visible": True, "x": 2600, "y": 20, "press_seq": 1, "press_ts": time.time()},
            "stale": False,
        }
        window._on_frame(meta, jpeg)
        deadline = time.monotonic() + 2.0
        while (window.video._pixmap is None or window.video._pixmap.isNull()) and time.monotonic() < deadline:
            _app().processEvents()
            time.sleep(0.01)
        assert window.video._pixmap is not None and not window.video._pixmap.isNull()
        assert window.video._meta.get("share_id") == "vdd1"
        assert window.video._meta.get("route") == "shared-vdd"
        assert window.video._pointer.get("visible") is True
        assert window.fps_label.text() == "帧率 1.0 · 新画面 1.0 fps"
        window._on_frame(dict(meta, seq=2), jpeg)
        assert window.fps_label.text() == "帧率 2.0 · 新画面 2.0 fps"
        assert "虚拟桌面VDD" in window.source_combo.toolTip()
        assert "路线 3" in window.source_combo.toolTip() and "整屏共享" in window.source_combo.toolTip()
        # Refresh state: waiting hint disappears once a frame exists.
        status["virtual_desktop"]["sessions"] = [_vdd_session(state="yielded", state_reason="user_note")]
        window._on_state(status)
        assert "等待画面" not in window.status_label.text()
        assert "AI 已让位" in window.status_label.text()
        assert "user_note" in window.source_combo.toolTip()
    finally:
        window._finish_quit()


def test_all_routes_switch_manually_and_manual_route_is_not_stolen() -> None:
    window = _make_window(debug=False)
    try:
        def _all_status(*, vdd: bool = True, shared2: bool = False) -> dict:
            status = _status("user", state="running")
            shared_sessions = [_shared_session("s1", "微信", last_action_at=10.0)]
            if shared2:
                shared_sessions.append(_shared_session("s2", "Edge", last_action_at=20.0, created_at=2.0))
            status["shared"] = {"pending_request": None, "approval": None, "sessions": shared_sessions}
            status["virtual_desktop"] = {
                "pending_request": None,
                "approval": None,
                "sessions": [_vdd_session()] if vdd else [],
            }
            return status

        window._on_state(_all_status())
        # Fallback priority when starting from no route: isolated -> shared -> vdd.
        assert window._route == "isolated"
        assert window._available_routes == {"isolated": True, "shared": True, "vdd": True}
        assert all(enabled for _text, _data, enabled in _route_items(window))

        # User switches to 共享桌面; only the viewer target changes, no session data changes.
        window._on_source_activated(1)
        assert window._route == "shared"
        assert window._shared_window_id == "s1"
        assert window._vdd_sessions and window._route2_sessions
        assert "共享桌面：共享中 1" in window.status_label.text()

        # AI operates another shared window: the route stays shared (it already is), the
        # window dropdown follows the new active shared window.
        window._on_state(_all_status(shared2=True))
        assert window._route == "shared"
        assert window._shared_window_id == "s2"
        assert window.window_combo.currentData() == "s2"

        # User switches to 虚拟桌面VDD; window controls hide.
        window._on_source_activated(2)
        assert window._route == "vdd"
        assert window.window_label.isHidden() and window.window_combo.isHidden()
        # AI activity on a shared window must NOT steal the user's VDD view.
        window._on_state(_all_status(shared2=True))
        assert window._route == "vdd"
        assert window.window_label.isHidden() and window.window_combo.isHidden()
        # Shared window selection data still follows in the background.
        assert window._shared_window_id == "s2"

        # User switches back to isolated; window controls return.
        window._on_source_activated(0)
        assert window._route == "isolated"
        assert not window.window_label.isHidden() and not window.window_combo.isHidden()
        # A newly approved share must not steal the isolated view and must not resend a
        # viewer target (the current route and source did not change).
        while not window.client._out.empty():
            window.client._out.get_nowait()
        status_new = _all_status(shared2=True)
        status_new["shared"]["sessions"].append(_shared_session("s3", "记事本", created_at=3.0))
        window._on_state(status_new)
        assert window._route == "isolated"
        assert window._shared_window_id == "s3"
        assert window.client._out.empty(), "unchanged route/state refreshes must not resend viewer targets"

        # Manually switching route sends only the new viewer target, with explicit route/share_id.
        window._on_source_activated(2)
        message = window.client._out.get_nowait()
        assert message == {"type": "viewer", "active": False, "route": "vdd", "share_id": "vdd1"}
    finally:
        window._finish_quit()


def test_invalid_current_route_falls_back_in_fixed_priority_order() -> None:
    window = _make_window(debug=False)
    try:
        status = _status("user", state="running")
        status["shared"] = {"sessions": [_shared_session("s1", "微信", last_action_at=1.0)]}
        status["virtual_desktop"] = {"sessions": [_vdd_session()]}
        window._on_state(status)
        window._on_source_activated(2)
        assert window._route == "vdd"
        # VDD released while isolated still running: fall back to isolated (priority 1).
        status["virtual_desktop"] = {"sessions": []}
        window._on_state(status)
        assert window._route == "isolated"
        assert window._vdd_session_id is None
        assert window._vdd_sessions == []
        # Isolated stops while shared remains: fall back to shared.
        status["state"] = "idle"
        status["control"] = {"owner": "user", "state": "user", "pending_request": None, "last_end_reason": None}
        window._on_state(status)
        assert window._route == "shared"
        assert window.window_label.isVisible() or not window.window_label.isHidden()
        # Shared revoked too: neutral empty state, fixed items disabled.
        status["shared"] = {"sessions": []}
        window._on_state(status)
        assert window._route is None
        assert window.status_label.text() == "隔离桌面未启动"
        assert "正在启动虚拟桌面" not in window.status_label.text()
        assert all(not enabled for _text, _data, enabled in _route_items(window))
        assert window.window_label.isHidden() and window.window_combo.isHidden()
        assert window.video._placeholder == "暂无可用画面"
    finally:
        window._finish_quit()


def test_shared_desktop_window_dropdown_lists_switches_and_follows_ai_action() -> None:
    window = _make_window(debug=False)
    try:
        def _shared_status(s1_at, s2_at) -> dict:
            status = _status("user", state="idle")
            status["shared"] = {
                "pending_request": None,
                "approval": None,
                "sessions": [
                    _shared_session("s1", "微信", last_action_at=s1_at, created_at=1.0),
                    _shared_session("s2", "Microsoft Edge", last_action_at=s2_at, created_at=2.0),
                ],
            }
            return status

        window._on_state(_shared_status(100.0, 50.0))
        assert window._route == "shared"
        # Both shared windows are listed; the most recent AI action is selected.
        assert window.window_combo.count() == 2
        assert window.window_combo.itemText(0) == "共享 1 · 微信"
        assert window.window_combo.itemText(1) == "共享 2 · Microsoft Edge"
        assert window.window_combo.itemData(0) == "s1" and window.window_combo.itemData(1) == "s2"
        assert "app.exe" in str(window.window_combo.itemData(0, Qt.ItemDataRole.ToolTipRole))
        assert window._shared_window_id == "s1"
        assert window.window_combo.currentData() == "s1"
        assert window.window_combo.isEnabled()
        assert "共享桌面窗口" in window.window_label.toolTip()

        # User selects the second shared window: preview subscription switches to s2.
        while not window.client._out.empty():
            window.client._out.get_nowait()
        window._on_window_activated(1)
        assert window._shared_window_id == "s2"
        assert window.window_combo.currentData() == "s2"
        message = window.client._out.get_nowait()
        assert message == {"type": "viewer", "active": False, "route": "shared", "share_id": "s2"}

        # A plain status refresh (timestamps unchanged) must not override the manual choice.
        window._on_state(_shared_status(100.0, 50.0))
        assert window._shared_window_id == "s2"
        assert window.window_combo.currentData() == "s2"

        # AI acts on s1 (last_action_at becomes newer): dropdown + preview follow s1.
        window._on_state(_shared_status(200.0, 50.0))
        assert window._shared_window_id == "s1"
        assert window.window_combo.currentData() == "s1"
        message = window.client._out.get_nowait()
        assert message == {"type": "viewer", "active": False, "route": "shared", "share_id": "s1"}

        # AI acts on s2: follows s2.
        window._on_state(_shared_status(200.0, 300.0))
        assert window._shared_window_id == "s2"
        assert window.window_combo.currentData() == "s2"
    finally:
        window._finish_quit()


def test_isolated_window_dropdown_follows_active_hwnd_but_respects_manual_choice() -> None:
    window = _make_window(debug=False)
    try:
        window._on_state(_status("user", state="running"))
        jpeg = _jpeg_bytes(320, 200)
        windows = [
            {"hwnd": 11, "title": "窗口 A", "minimized": False},
            {"hwnd": 22, "title": "窗口 B", "minimized": False},
            {"hwnd": 33, "title": "窗口 C", "minimized": True},
        ]
        base = {"seq": 1, "width": 320, "height": 200, "capture_width": 320, "capture_height": 200, "stale": False, "windows": windows}

        # Worker reports active_hwnd=11: dropdown selects it.
        window._on_frame(dict(base, active_hwnd=11), jpeg)
        assert window.window_combo.count() == 3
        assert window.window_combo.currentData() == 11
        assert window._selected_window_hwnd == 11
        assert "已最小化" in window.window_combo.itemText(2)
        assert window.window_combo.isEnabled()

        # User manually switches to 22; this sends an activate message.
        while not window.client._out.empty():
            window.client._out.get_nowait()
        window._on_window_activated(1)
        assert window.window_combo.currentData() == 22
        assert window.client._out.get_nowait() == {"type": "input", "action": "window", "op": "activate", "hwnd": 22}

        # Repeated frames with the same AI active window (11) must not override the user's choice.
        window._on_frame(dict(base, seq=2, active_hwnd=11), jpeg)
        assert window.window_combo.currentData() == 22
        assert window._selected_window_hwnd == 22

        # AI actually switches active window to 33: dropdown follows the new active window.
        window._on_frame(dict(base, seq=3, active_hwnd=33), jpeg)
        assert window.window_combo.currentData() == 33
        assert window._selected_window_hwnd == 33

        # AI takes control: the activation dropdown is disabled (view still follows active).
        window._on_state(_status("ai", state="running"))
        assert window.window_combo.isEnabled() is False
    finally:
        window._finish_quit()


def test_shared_route_without_windows_shows_placeholder_and_disabled_dropdown() -> None:
    window = _make_window(debug=False)
    try:
        window._status = _status("user", state="idle")
        window._connected = True
        window._route = "shared"
        window._route2_sessions = []
        window._available_routes = {"isolated": False, "shared": False, "vdd": False}
        window._update_controls()
        window._refresh_status_text()
        assert not window.window_label.isHidden() and not window.window_combo.isHidden()
        assert window.window_combo.isEnabled() is False
        assert window.window_combo.count() == 1
        assert window.window_combo.itemText(0) == "暂无共享窗口"
        assert window.status_label.text() == "共享桌面：暂无共享窗口"
    finally:
        window._finish_quit()


def test_vdd_multi_window_request_summary_and_return_selected_window(monkeypatch) -> None:
    window = _make_window(debug=False)
    try:
        posted: list[tuple[str, dict]] = []
        monkeypatch.setattr(window.client, "post_control", lambda action, **kwargs: posted.append((action, kwargs)))
        pending = {
            "id": 9,
            "kind": "virtual_desktop",
            "scope": "interact",
            "reason": "批量接管",
            "remaining_seconds": 8.0,
            "title": "记事本",
            "exe": "notepad.exe",
            "pid": 10,
            "window_id": "win-1",
            "window_count": 2,
            "windows": [
                {"window_id": "win-1", "hwnd": 1, "pid": 10, "exe": "notepad.exe", "title": "记事本", "class_name": "Notepad"},
                {"window_id": "win-2", "hwnd": 2, "pid": 20, "exe": "msedge.exe", "title": "浏览器", "class_name": "Chrome_WidgetWin_1"},
            ],
        }
        status = _status("user", state="running")
        status["virtual_desktop"] = {"pending_request": pending, "approval": None, "sessions": []}
        window._on_state(status)
        assert "2 个窗口" in window.status_label.text()
        assert ("记事本" in window.status_label.text()) or ("浏览器" in window.status_label.text())
        tooltip = window.status_label.toolTip()
        assert "以下 2 个窗口" in tooltip
        assert "浏览器" in tooltip and "win-2" in tooltip and "msedge.exe" in tooltip

        active = _status("user", state="idle")
        active["virtual_desktop"] = {
            "pending_request": None,
            "approval": None,
            "sessions": [
                _vdd_session(
                    moved_windows=[
                        {"hwnd": 555, "window_id": "win-22b", "pid": 4242, "class_name": "Notepad", "title": "记事本", "added_by": "attach_window"},
                        {"hwnd": 556, "window_id": "win-22c", "pid": 4243, "class_name": "Chrome_WidgetWin_1", "title": "浏览器", "added_by": "request"},
                    ],
                )
            ],
        }
        window._on_state(active)
        assert not window.vdd_return_label.isHidden()
        assert not window.vdd_return_combo.isHidden() and not window.vdd_return_btn.isHidden()
        assert window.vdd_return_combo.count() == 2
        assert [window.vdd_return_combo.itemData(i) for i in range(2)] == ["win-22b", "win-22c"]
        assert "记事本" in window.vdd_return_combo.itemText(0)
        assert window.vdd_return_btn.isEnabled() and window.vdd_return_combo.isEnabled()

        window.vdd_return_combo.setCurrentIndex(1)
        window._on_vdd_return_selected()
        assert posted == [("detach_vdd_window", {"window_ids": ["win-22c"], "source": "user_click", "timeout": 30.0})]
        assert window.vdd_return_btn.isEnabled() is False
        assert "正在返还" in window.vdd_return_btn.text()
        window._on_vdd_return_selected()  # ignored while in flight
        assert len(posted) == 1

        # Failure keeps a persistent error and re-enables retry.
        window._on_action_result("detach_vdd_window", False, {"ok": False, "error": "restore failed"})
        assert window._vdd_action_pending is None
        assert not window.share_error_label.isHidden()
        assert "restore failed" in window.share_error_label.toolTip()
        assert window.vdd_return_btn.isEnabled() is True

        # Success applies updated sessions and rebuilds the combo.
        updated = _status("user", state="idle")
        updated["virtual_desktop"] = {
            "pending_request": None,
            "approval": None,
            "sessions": [
                _vdd_session(
                    moved_windows=[
                        {"hwnd": 555, "window_id": "win-22b", "pid": 4242, "class_name": "Notepad", "title": "记事本", "added_by": "attach_window"},
                    ],
                    returned_windows=[556],
                )
            ],
        }
        window._on_action_result("detach_vdd_window", True, {"ok": True, "status": updated})
        assert window._vdd_action_pending is None and window._vdd_error == ""
        assert window.vdd_return_combo.count() == 1
        assert window.vdd_return_combo.itemData(0) == "win-22b"
        assert window.vdd_return_btn.isEnabled() is True

        # No migrated windows: controls stay visible but disabled; revoke remains available.
        no_moved = _status("user", state="idle")
        no_moved["virtual_desktop"] = {
            "pending_request": None,
            "approval": None,
            "sessions": [_vdd_session(moved_windows=[], launched_windows=[{"hwnd": 7000, "window_id": "win-1b58", "title": "AI Launched"}])],
        }
        window._on_state(no_moved)
        assert not window.vdd_return_btn.isHidden() and not window.vdd_return_combo.isHidden()
        assert window.vdd_return_btn.isEnabled() is False
        assert window.vdd_return_combo.isEnabled() is False
        assert "暂无迁入窗口" in window.vdd_return_combo.currentText()
        assert not window.vdd_revoke_btn.isHidden()

        # No VDD sessions: return controls hidden again.
        window._on_state(_status("user", state="idle"))
        assert window.vdd_return_btn.isHidden() and window.vdd_return_combo.isHidden() and window.vdd_return_label.isHidden()
    finally:
        window._finish_quit()


def test_isolated_desktop_status_wording_never_says_virtual_desktop() -> None:
    window = _make_window(debug=False)
    try:
        window._connected = True
        cases = [
            ("idle", "隔离桌面未启动"),
            ("starting", "正在启动隔离桌面…"),
            ("paused", "隔离桌面已暂停"),
            ("failed", "隔离桌面不可用"),
        ]
        for state, expected in cases:
            # Route isolated requires running/paused, so verify wording via stored state even
            # for transitional states (starting/failed/idle show the neutral route state).
            window._status = _status("user", state=state)
            window._route = "isolated" if state == "paused" else None
            window._owner = "user"
            window._pending = None
            window._refresh_status_text()
            text = window.status_label.text()
            assert expected in text, (state, text)
            assert "虚拟桌面" not in text, (state, text)
        # A paused isolated desktop is still selectable (shows the held picture).
        status = _status("user", state="paused")
        window._on_state(status)
        assert window._route == "isolated"
        assert window._available_routes["isolated"] is True
        assert window.status_label.text() == "隔离桌面已暂停"
    finally:
        window._finish_quit()


def test_preview_client_sends_explicit_route_protocol_and_keeps_legacy_names() -> None:
    _app()
    client = PreviewClient(1, "token")
    sent: list[dict] = []
    client.send_json = lambda message: sent.append(message)  # type: ignore[method-assign]
    client.set_viewer_active(True)
    client.set_viewer_target(True, "isolated")
    client.set_viewer_target(True, "shared", "s1")
    client.set_viewer_target(True, "vdd", "vdd1")
    client.set_viewer_target(False, "desktop")
    client.set_viewer_target(True, "vdd", None)
    assert sent == [
        {"type": "viewer", "active": True, "route": "isolated"},
        {"type": "viewer", "active": True, "route": "isolated"},
        {"type": "viewer", "active": True, "route": "shared", "share_id": "s1"},
        {"type": "viewer", "active": True, "route": "vdd", "share_id": "vdd1"},
        {"type": "viewer", "active": False, "route": "isolated"},
        {"type": "viewer", "active": True, "route": "vdd"},
    ]
    client.close()
