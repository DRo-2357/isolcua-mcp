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
        assert "共享中 1" in window.status_label.text()
        assert "AI 已让位" in window.status_label.text()
        assert "微信" in window.share_revoke_btn.toolTip()
        # All pictures live in the main window: no separate shared preview window.
        assert not hasattr(window, "shared_preview_btn")
        assert not hasattr(window, "_shared_preview_window")
        assert not window.source_label.isHidden() and not window.source_combo.isHidden()
        assert [window.source_combo.itemData(i) for i in range(window.source_combo.count())] == ["desktop", "s1"]
        # A newly approved share is shown automatically in the main window's canvas.
        assert window._source == "s1"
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
        # Switching sources is manual and read-only mode toggles per source.
        window._on_source_activated(0)
        assert window._source == "desktop"
        assert window.video._user_control is True and window.video._show_ai_pointer is False
        window._on_source_activated(1)
        assert window._source == "s1"
        assert window.video._user_control is False and window.video._show_ai_pointer is True
        # A yielded status update updates the source tooltip.
        window._on_state(active)
        assert "target_foreground" in window.source_combo.toolTip()
        # Revoking all shares returns to the desktop source and hides the selector.
        window._on_state(_status("user", state="running"))
        assert window.share_revoke_btn.isHidden()
        assert window.source_combo.isHidden() and window.source_label.isHidden()
        assert window._source == "desktop"
        assert "共享中" not in window.status_label.text()
    finally:
        window._finish_quit()


def test_shared_occluded_frame_shows_no_stale_warning() -> None:
    window = _make_window(debug=False)
    try:
        status = _status("user", state="running")
        status["shared"] = {
            "pending_request": None,
            "sessions": [
                {"share_id": "s1", "title": "Edge", "exe": "msedge.exe", "scope": "interact", "state": "active", "state_reason": ""}
            ],
        }
        window._on_state(status)
        assert window._source == "s1"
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

        # Server-side completion: session appears and loading clears.
        done = _status("user", state="running")
        done["shared"] = {
            "pending_request": None,
            "approval": {"approval_id": "a1", "request_id": 3, "source": "user_click", "state": "approved", "duration_ms": 120.0, "error": ""},
            "sessions": [{"share_id": "s1", "title": "微信", "exe": "Weixin.exe", "scope": "interact", "state": "active", "approved_by": "user_click"}],
        }
        window._on_state(done)
        assert window._share_action_pending is None
        assert window._share_error == ""
        assert window.share_allow_btn.isHidden()
        assert window._source == "s1"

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

        active = _status("user", state="running")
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
        assert window._source == "vdd1"
        items = [window.source_combo.itemText(i) for i in range(window.source_combo.count())]
        assert any("虚拟桌面 vdd1" in text and "整屏共享" in text for text in items), items
        assert "路线 3" in window.source_combo.toolTip() and "整屏共享" in window.source_combo.toolTip()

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
