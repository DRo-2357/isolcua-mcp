"""PySide6 native monitor window + system tray for the isolated desktop."""

from __future__ import annotations

import logging
import math
import sys
import threading
import time
from collections import deque
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QCloseEvent,
    QColor,
    QHideEvent,
    QIcon,
    QImage,
    QInputMethodEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShowEvent,
    QStandardItem,
    QStandardItemModel,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizeGrip,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)
from windows_mcp_isolated.config import PREVIEW_FPS_CAPS
from windows_mcp_isolated.monitor.client import PreviewClient

logger = logging.getLogger("wmis.monitor")

# Frames are never reused any more: after this many seconds without a new frame the
# toolbar says so, instead of leaving the window looking frozen.
STALE_PICTURE_SECONDS = 2.0

# Fixed route choices shown in the monitor's 画面路线 dropdown (order is the UI order).
ROUTE_ISOLATED = "isolated"
ROUTE_SHARED = "shared"
ROUTE_VDD = "vdd"
ROUTE_LABELS: list[tuple[str, str]] = [
    (ROUTE_ISOLATED, "隔离桌面"),
    (ROUTE_SHARED, "共享桌面"),
    (ROUTE_VDD, "虚拟桌面VDD"),
]

SPECIAL_KEYS: dict[int, str] = {
    Qt.Key.Key_Return: "Enter",
    Qt.Key.Key_Enter: "Enter",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Escape: "Escape",
    Qt.Key.Key_Backspace: "Backspace",
    Qt.Key.Key_Delete: "Delete",
    Qt.Key.Key_Left: "ArrowLeft",
    Qt.Key.Key_Right: "ArrowRight",
    Qt.Key.Key_Up: "ArrowUp",
    Qt.Key.Key_Down: "ArrowDown",
    Qt.Key.Key_Home: "Home",
    Qt.Key.Key_End: "End",
    Qt.Key.Key_PageUp: "PageUp",
    Qt.Key.Key_PageDown: "PageDown",
    Qt.Key.Key_Insert: "Insert",
    **{getattr(Qt.Key, f"Key_F{i}"): f"F{i}" for i in range(1, 13)},
}


_POWER_THROTTLING_DISABLED = False


def _disable_power_throttling() -> None:
    """Keep the monitor process on performance cores while a video/Edge is active.

    Windows EcoQoS execution-speed throttling otherwise moves this background
    process to efficiency cores, turning 1080p JPEG decode from ~10 ms to ~45 ms.
    """
    global _POWER_THROTTLING_DISABLED
    if _POWER_THROTTLING_DISABLED:
        return
    _POWER_THROTTLING_DISABLED = True
    if sys.platform != "win32":
        return
    try:
        import ctypes

        class _State(ctypes.Structure):
            _fields_ = [
                ("Version", ctypes.c_ulong),
                ("ControlMask", ctypes.c_ulong),
                ("StateMask", ctypes.c_ulong),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=False)
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        k32.SetProcessInformation.restype = ctypes.c_int
        state = _State(1, 1, 0)
        k32.SetProcessInformation(k32.GetCurrentProcess(), 4, ctypes.byref(state), ctypes.sizeof(state))
    except Exception:
        pass
    try:
        import cv2

        cv2.setNumThreads(1)
    except Exception:
        pass


def _make_icon(color: str) -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(QPen(QColor("#0b1018"), 3))
    painter.setBrush(QBrush(QColor(color)))
    painter.drawEllipse(5, 5, 54, 54)
    painter.setPen(QPen(QColor("#ffffff"), 4))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(15, 17, 34, 23, 3, 3)
    painter.drawLine(23, 47, 41, 47)
    painter.end()
    return QIcon(pix)


class FrameDecoder(QObject):
    """Decodes JPEG frames off the GUI thread and keeps only the newest one.

    Decoding a 1728x1080 JPEG on the GUI thread used to make the window fall
    behind whenever frames arrived faster than they could be painted; the Qt
    signal queue then grew without bound and the picture lagged further and
    further behind the hidden desktop.
    """

    decoded = Signal(dict, object)

    def __init__(self, parent: QObject | None = None, *, workers: int = 2) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: deque[tuple[int, dict[str, Any], bytes]] = deque()
        self._stop = threading.Event()
        self._dropped = 0
        self._decoded = 0
        self._next_order = 0
        self._last_emitted_order = -1
        self._target_w = 0
        self._target_h = 0
        self._target_dpr = 1.0
        self._worker_count = max(1, int(workers))
        self._threads: list[threading.Thread] = []
        for index in range(self._worker_count):
            thread = threading.Thread(
                target=self._run,
                name=f"wmis-monitor-decode-{index + 1}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()
        self._thread = self._threads[0]

    def set_target_size(self, width: int, height: int, dpr: float = 1.0) -> None:
        """Pre-scale decoded frames off the GUI thread to the video widget's target box."""
        try:
            w = max(0, int(width))
            h = max(0, int(height))
            d = max(0.5, float(dpr or 1.0))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._target_w, self._target_h, self._target_dpr = w, h, d

    def submit(self, meta: dict[str, Any], data: bytes) -> None:
        with self._cond:
            order = self._next_order
            self._next_order += 1
            # Keep a small bounded queue; 2 workers can decode 1080p frames in parallel,
            # and if the GUI/decoder falls behind the oldest pending frame is discarded.
            max_pending = max(2, self._worker_count * 2)
            while len(self._queue) >= max_pending:
                self._queue.popleft()
                self._dropped += 1
            self._queue.append((order, dict(meta or {}), data))
            self._cond.notify()

    def _run(self) -> None:
        try:
            import cv2
            import numpy as np
        except Exception:  # noqa: BLE001
            cv2 = None
            np = None
        while True:
            with self._cond:
                while not self._stop.is_set() and not self._queue:
                    self._cond.wait(0.2)
                if self._stop.is_set() and not self._queue:
                    return
                if not self._queue:
                    continue
                order, meta, data = self._queue.popleft()
            image = None
            # OpenCV releases the GIL inside imdecode, so decoding 1080p JPEGs here does
            # not starve the Qt GUI thread (QImage.fromData held the GIL on this build).
            if cv2 is not None and np is not None:
                try:
                    arr = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
                    if arr is not None and getattr(arr, "ndim", 0) == 3 and arr.shape[2] == 3:
                        h, w = int(arr.shape[0]), int(arr.shape[1])
                        with self._lock:
                            tw, th, dpr = self._target_w, self._target_h, self._target_dpr
                        if tw > 0 and th > 0:
                            # Only downscale in the worker; larger monitor windows keep the
                            # source pixels and let the existing smooth painter upscale.
                            scale = min(tw / float(w), th / float(h), 1.0)
                            out_w = max(1, int(round(w * scale)))
                            out_h = max(1, int(round(h * scale)))
                            if (out_w, out_h) != (w, h):
                                arr = cv2.resize(arr, (out_w, out_h), interpolation=cv2.INTER_AREA)
                                h, w = out_h, out_w
                        stride = int(arr.strides[0])
                        image = QImage(arr.data, w, h, stride, QImage.Format.Format_BGR888).copy()
                        if tw > 0 and th > 0 and abs(dpr - 1.0) > 1e-6:
                            image.setDevicePixelRatio(dpr)
                except Exception:  # noqa: BLE001
                    image = None
            if image is None or image.isNull():
                try:
                    image = QImage.fromData(data, "JPEG")
                except Exception:
                    continue
            if image.isNull():
                continue
            with self._cond:
                # Two workers may finish out of order; never let an older frame overwrite
                # a newer decoded picture. Drop stale results and newer pending duplicates.
                if order < self._last_emitted_order:
                    self._dropped += 1
                    continue
                self._last_emitted_order = order
                self._decoded += 1
            self.decoded.emit(meta, image)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"decoded": self._decoded, "dropped": self._dropped}

    def stop(self) -> None:
        with self._cond:
            self._stop.set()
            self._cond.notify_all()


class VideoWidget(QWidget):
    """Displays decoded frames, the AI logical pointer overlay, and routes takeover input."""

    input_message = Signal(dict)
    frame_painted = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.setMinimumSize(640, 360)
        self._pixmap: QPixmap | None = None
        self._frame_size = QSize()
        self._meta: dict[str, Any] = {}
        self._placeholder = "等待隔离桌面画面…"
        self._pointer: dict[str, Any] = {}
        self._degraded_rects: list[tuple[float, float, float, float]] = []
        self._user_control = False
        self._show_ai_pointer = True
        self._mouse_down = False
        self._button = "left"
        self._buttons = 0
        self._click_count = 1
        self._last_move = 0.0
        self._last_press_seq = 0
        self._ripple_started = 0.0
        self._ripple_timer = QTimer(self)
        self._ripple_timer.setInterval(33)
        self._ripple_timer.timeout.connect(self._on_ripple_tick)

        self._toast = QLabel(self)
        self._toast.setStyleSheet(
            "background: rgba(17,24,39,235); color:#f9fafb; border:1px solid #374151; "
            "border-radius:8px; padding:8px 14px; font-size:13px;"
        )
        self._toast.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._toast.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._toast.hide()
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self._toast.hide)

        self._diag_label = QLabel(self)
        self._diag_label.setStyleSheet(
            "background: rgba(0,0,0,180); color:#a7f3d0; border:1px solid #334155; "
            "border-radius:4px; padding:4px 8px; font-family:Consolas,monospace; font-size:11px;"
        )
        self._diag_label.move(10, 10)
        self._diag_label.hide()

    # ------------------------------------------------------------------ UI helpers
    def show_message(self, text: str, duration_ms: int = 3200) -> None:
        self._toast.setText(text)
        self._toast.adjustSize()
        self._position_overlay(self._toast)
        self._toast.show()
        self._toast.raise_()
        self._toast_timer.start(duration_ms)

    def _position_overlay(self, label: QLabel) -> None:
        label.adjustSize()
        x = max(8, (self.width() - label.width()) // 2)
        y = max(8, self.height() - label.height() - 22)
        label.move(x, y)

    def set_diag_visible(self, visible: bool) -> None:
        self._diag_label.setVisible(bool(visible))

    def set_diag_text(self, text: str) -> None:
        self._diag_label.setText(text)
        self._diag_label.adjustSize()

    def set_control_state(self, user_control: bool, show_ai_pointer: bool) -> None:
        changed = user_control != self._user_control
        self._user_control = bool(user_control)
        self._show_ai_pointer = bool(show_ai_pointer)
        if changed:
            if self._user_control:
                self.setCursor(Qt.CursorShape.CrossCursor)
            else:
                self.unsetCursor()
                self._mouse_down = False
        self.update()

    def content_rect(self) -> QRectF:
        w, h = float(self.width()), float(self.height())
        if self._frame_size.width() <= 0 or self._frame_size.height() <= 0:
            return QRectF(0.0, 0.0, w, h)
        fw, fh = float(self._frame_size.width()), float(self._frame_size.height())
        scale = min(w / fw, h / fh)
        tw, th = fw * scale, fh * scale
        return QRectF((w - tw) / 2.0, (h - th) / 2.0, tw, th)

    def set_frame(self, meta: dict[str, Any], jpeg: bytes) -> None:
        """Decode and show one frame (synchronous; used by tests and as a fallback)."""
        image = QImage.fromData(jpeg, "JPEG")
        if image.isNull():
            return
        self.set_image(meta, image)

    def set_image(self, meta: dict[str, Any], image: QImage) -> None:
        """Show an already decoded frame; must run on the GUI thread."""
        if image is None or image.isNull():
            return
        self._pixmap = QPixmap.fromImage(image)
        # Keep the logical size for aspect fitting/pointer mapping (pre-scaled frames
        # may carry a devicePixelRatio > 1 on high-DPI displays).
        try:
            logical = image.deviceIndependentSize()
            self._frame_size = QSize(max(1, int(round(logical.width()))), max(1, int(round(logical.height()))))
        except Exception:
            self._frame_size = image.size()
        self._meta = dict(meta or {})
        self._apply_pointer_state()
        self.update()

    def clear_frame(self, placeholder: str = "等待隔离桌面画面…") -> None:
        self._pixmap = None
        self._frame_size = QSize()
        self._meta = {}
        self._pointer = {}
        self._degraded_rects = []
        self._placeholder = placeholder
        self.update()

    def set_placeholder(self, placeholder: str) -> None:
        self._placeholder = placeholder
        if self._pixmap is None or self._pixmap.isNull():
            self.update()

    def set_degraded(self, meta: dict[str, Any], hwnds: set[int]) -> None:
        """Mark windows whose picture is the last valid bitmap (capture failed / quarantined)."""
        rects: list[tuple[float, float, float, float]] = []
        if hwnds:
            capture_w = float(meta.get("capture_width") or 0)
            capture_h = float(meta.get("capture_height") or 0)
            origin_x = float(meta.get("origin_x") or 0)
            origin_y = float(meta.get("origin_y") or 0)
            if capture_w > 0 and capture_h > 0:
                for window in meta.get("windows") or []:
                    try:
                        hwnd = int(window.get("hwnd") or 0)
                    except Exception:
                        continue
                    if hwnd not in hwnds:
                        continue
                    rect = window.get("rect") or {}
                    left = (float(rect.get("left", 0)) - origin_x) / capture_w
                    top = (float(rect.get("top", 0)) - origin_y) / capture_h
                    right = (float(rect.get("right", 0)) - origin_x) / capture_w
                    bottom = (float(rect.get("bottom", 0)) - origin_y) / capture_h
                    rects.append((max(0.0, left), max(0.0, top), min(1.0, right), min(1.0, bottom)))
        if rects != self._degraded_rects:
            self._degraded_rects = rects
            self.update()

    def _apply_pointer_state(self) -> None:
        pointer = self._meta.get("pointer")
        if isinstance(pointer, dict):
            self._pointer = pointer
            press_seq = int(pointer.get("press_seq") or 0)
            if press_seq != self._last_press_seq:
                self._last_press_seq = press_seq
                self._ripple_started = time.time()
                self._ripple_timer.start()

    def _on_ripple_tick(self) -> None:
        if time.time() - self._ripple_started > 0.55:
            self._ripple_timer.stop()
        self.update()

    def paintEvent(self, event: QEvent) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        target = self.content_rect()
        need_smooth = True
        if self._pixmap is not None and not self._pixmap.isNull():
            dpr = float(self.devicePixelRatioF() or 1.0)
            need_smooth = not (
                abs(target.width() * dpr - self._pixmap.width()) <= 1.5
                and abs(target.height() * dpr - self._pixmap.height()) <= 1.5
            )
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, need_smooth)
        painter.fillRect(self.rect(), QColor("#070b12"))
        if self._pixmap is not None and not self._pixmap.isNull():
            painter.drawPixmap(target, self._pixmap, QRectF(self._pixmap.rect()))
        else:
            painter.setPen(QColor("#64748b"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._placeholder)

        for nx0, ny0, nx1, ny1 in self._degraded_rects:
            box = QRectF(
                target.left() + nx0 * target.width(),
                target.top() + ny0 * target.height(),
                (nx1 - nx0) * target.width(),
                (ny1 - ny0) * target.height(),
            )
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#f59e0b"), 2.0, Qt.PenStyle.DashLine))
            painter.drawRect(box)
            painter.setPen(QColor("#f59e0b"))
            painter.drawText(
                box.adjusted(6, 4, 0, 0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                "画面降级（沿用上一张有效画面）",
            )

        if self._show_ai_pointer and not self._user_control:
            self._paint_ai_pointer(painter, target)
        painter.end()
        if self._pixmap is not None and not self._pixmap.isNull():
            try:
                seq = int((self._meta or {}).get("seq") or 0)
            except (TypeError, ValueError):
                seq = 0
            self.frame_painted.emit(seq)

    def _paint_ai_pointer(self, painter: QPainter, target: QRectF) -> None:
        pointer = self._pointer
        if not pointer or not pointer.get("visible"):
            return
        cw = float(self._meta.get("capture_width") or 0)
        ch = float(self._meta.get("capture_height") or 0)
        if cw <= 0 or ch <= 0:
            return
        ox = float(self._meta.get("origin_x") or 0)
        oy = float(self._meta.get("origin_y") or 0)
        nx = (float(pointer.get("x") or 0) - ox) / cw
        ny = (float(pointer.get("y") or 0) - oy) / ch
        nx = max(0.0, min(1.0, nx))
        ny = max(0.0, min(1.0, ny))
        x = target.left() + nx * target.width()
        y = target.top() + ny * target.height()

        # Short click ripple so discrete clicks are visible even at 10 fps.
        press_ts = float(pointer.get("press_ts") or 0.0)
        age = time.time() - press_ts
        if 0.0 <= age < 0.55:
            progress = age / 0.55
            radius = 7.0 + progress * 28.0
            alpha = int(210 * (1.0 - progress))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(255, 180, 60, alpha), 2.6))
            painter.drawEllipse(QPointF(x, y), radius, radius)

        path = QPainterPath()
        path.moveTo(x, y)
        path.lineTo(x, y + 21.0)
        path.lineTo(x + 5.4, y + 16.0)
        path.lineTo(x + 9.1, y + 24.0)
        path.lineTo(x + 12.5, y + 22.4)
        path.lineTo(x + 8.9, y + 14.8)
        path.lineTo(x + 15.8, y + 14.6)
        path.closeSubpath()
        painter.setPen(QPen(QColor("#0b1018"), 3.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(QBrush(QColor("#ffd166")))
        painter.drawPath(path)

        # Small "AI" badge attached to the pointer.
        badge_x = x + 16.0
        badge_y = y + 19.0
        badge_w, badge_h = 22.0, 15.0
        if badge_x + badge_w > target.right() - 2:
            badge_x = x - badge_w - 4.0
        if badge_y + badge_h > target.bottom() - 2:
            badge_y = y - badge_h - 4.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(11, 16, 24, 205)))
        painter.drawRoundedRect(QRectF(badge_x, badge_y, badge_w, badge_h), 4.0, 4.0)
        font = painter.font()
        font.setPixelSize(10)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#ffd166"))
        painter.drawText(QRectF(badge_x, badge_y, badge_w, badge_h), Qt.AlignmentFlag.AlignCenter, "AI")

    # ------------------------------------------------------------------ Qt events
    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._position_overlay(self._toast)

    def _normalized(self, pos: QPointF) -> tuple[float, float]:
        target = self.content_rect()
        nx = (pos.x() - target.left()) / max(1.0, target.width())
        ny = (pos.y() - target.top()) / max(1.0, target.height())
        return max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny))

    @staticmethod
    def _button_name(button: Qt.MouseButton) -> str:
        if button == Qt.MouseButton.RightButton:
            return "right"
        if button == Qt.MouseButton.MiddleButton:
            return "middle"
        return "left"

    @staticmethod
    def _button_mask(buttons: Qt.MouseButton) -> int:
        mask = 0
        if buttons & Qt.MouseButton.LeftButton:
            mask |= 1
        if buttons & Qt.MouseButton.RightButton:
            mask |= 2
        if buttons & Qt.MouseButton.MiddleButton:
            mask |= 4
        return mask

    @staticmethod
    def _modifier_names(mods: Qt.KeyboardModifier) -> list[str]:
        result: list[str] = []
        if mods & Qt.KeyboardModifier.ControlModifier:
            result.append("ctrl")
        if mods & Qt.KeyboardModifier.AltModifier:
            result.append("alt")
        if mods & Qt.KeyboardModifier.ShiftModifier:
            result.append("shift")
        if mods & Qt.KeyboardModifier.MetaModifier:
            result.append("meta")
        return result

    def _send_pointer(
        self,
        event_name: str,
        pos: QPointF,
        *,
        button: str = "left",
        buttons: int = 0,
        clicks: int = 1,
        modifiers: list[str] | None = None,
    ) -> bool:
        if not self._user_control:
            return False
        nx, ny = self._normalized(pos)
        self.input_message.emit(
            {
                "type": "input",
                "action": "pointer",
                "event": event_name,
                "nx": round(nx, 5),
                "ny": round(ny, 5),
                "button": button,
                "buttons": int(buttons),
                "clicks": int(clicks),
                "modifiers": modifiers or [],
            }
        )
        return True

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if not self._user_control:
            event.accept()
            return
        self._mouse_down = True
        self._button = self._button_name(event.button())
        self._buttons = self._button_mask(event.buttons())
        self._click_count = 1
        self._send_pointer(
            "down",
            event.position(),
            button=self._button,
            buttons=self._buttons,
            clicks=1,
            modifiers=self._modifier_names(event.modifiers()),
        )
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._user_control:
            event.accept()
            return
        self._mouse_down = True
        self._button = self._button_name(event.button())
        self._buttons = self._button_mask(event.buttons())
        self._click_count = 2
        self._send_pointer(
            "down",
            event.position(),
            button=self._button,
            buttons=self._buttons,
            clicks=2,
            modifiers=self._modifier_names(event.modifiers()),
        )
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._user_control:
            return
        now = time.monotonic()
        if self._mouse_down:
            if now - self._last_move < 0.016:
                return
            self._last_move = now
            self._send_pointer(
                "move",
                event.position(),
                button=self._button,
                buttons=self._button_mask(event.buttons()),
                clicks=self._click_count,
                modifiers=self._modifier_names(event.modifiers()),
            )
        elif now - self._last_move > 0.05:
            self._last_move = now
            self._send_pointer(
                "move",
                event.position(),
                button=self._button_name(event.button()),
                buttons=0,
                modifiers=self._modifier_names(event.modifiers()),
            )

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._user_control or not self._mouse_down:
            return
        self._mouse_down = False
        self._send_pointer(
            "up",
            event.position(),
            button=self._button,
            buttons=0,
            clicks=self._click_count,
            modifiers=self._modifier_names(event.modifiers()),
        )
        self._click_count = 1
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if not self._user_control:
            event.ignore()
            return
        nx, ny = self._normalized(event.position())
        delta = event.angleDelta()
        dx = float(delta.x())
        dy = float(-delta.y())
        if dx or dy:
            self.input_message.emit(
                {"type": "input", "action": "wheel", "nx": round(nx, 5), "ny": round(ny, 5), "dx": dx, "dy": dy}
            )
        event.accept()

    def _key_name(self, event: QKeyEvent) -> str:
        key = event.key()
        if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
            return chr(key).lower()
        if Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
            return chr(key)
        text = event.text()
        if text and text.isprintable():
            return text
        return ""

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if not self._user_control:
            event.accept()
            return
        mods = event.modifiers()
        mod_list = self._modifier_names(mods)
        special = SPECIAL_KEYS.get(int(event.key()))
        ctrl_like = bool(
            mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
        )
        if special or ctrl_like:
            key_name = special or self._key_name(event)
            if key_name:
                self.input_message.emit(
                    {
                        "type": "input",
                        "action": "key",
                        "event": "down",
                        "key": key_name,
                        "code": "",
                        "modifiers": mod_list,
                        "repeat": event.isAutoRepeat(),
                    }
                )
            event.accept()
            return
        text = event.text()
        if text and text.isprintable():
            self.input_message.emit({"type": "input", "action": "text", "text": text})
        event.accept()

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if not self._user_control:
            event.accept()
            return
        mods = event.modifiers()
        special = SPECIAL_KEYS.get(int(event.key()))
        ctrl_like = bool(
            mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
        )
        if (special or ctrl_like) and not event.isAutoRepeat():
            key_name = special or self._key_name(event)
            if key_name:
                self.input_message.emit(
                    {
                        "type": "input",
                        "action": "key",
                        "event": "up",
                        "key": key_name,
                        "code": "",
                        "modifiers": self._modifier_names(mods),
                    }
                )
        event.accept()

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:  # noqa: N802
        if self._user_control:
            text = event.commitString()
            if text:
                self.input_message.emit({"type": "input", "action": "text", "text": text})
        event.accept()

    def inputMethodQuery(self, query: Qt.InputMethodQuery):  # noqa: N802
        if query == Qt.InputMethodQuery.ImEnabled:
            return True
        return super().inputMethodQuery(query)


class ElidedStatusLabel(QLabel):
    """Status label that can shrink to its minimum width and elides long text.

    The toolbar has a fixed-width info cluster; when a pending request plus stale or
    degraded hints leave little room, this label gives up space instead of forcing
    neighboring fixed-width widgets to overlap.
    """

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        return QSize(40, hint.height())

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        metrics = self.fontMetrics()
        rect = self.contentsRect()
        text = metrics.elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        painter.drawText(rect, int(self.alignment() | Qt.AlignmentFlag.AlignVCenter), text)
        painter.end()


class MonitorWindow(QMainWindow):
    def __init__(self, client: PreviewClient, *, debug: bool = False, runtime_dir: str | None = None) -> None:
        super().__init__()
        _disable_power_throttling()
        self.client = client
        self.debug = bool(debug)
        self.runtime_dir = runtime_dir
        self._status: dict[str, Any] = {}
        self._connected = False
        self._quitting = False
        self._viewer_active = False
        self._hidden_notice_shown = False
        self._owner = "user"
        self._pending: dict[str, Any] | None = None
        self._pending_deadline: float | None = None
        self._shared_pending: dict[str, Any] | None = None
        self._shared_pending_deadline: float | None = None
        self._shared_approval: dict[str, Any] | None = None
        self._share_action_pending: dict[str, Any] | None = None
        self._vdd_pending: dict[str, Any] | None = None
        self._vdd_pending_deadline: float | None = None
        self._vdd_approval: dict[str, Any] | None = None
        self._vdd_action_pending: dict[str, Any] | None = None
        self._vdd_sessions: list[dict[str, Any]] = []
        self._vdd_return_signature: tuple[tuple[str, str], ...] | None = None
        self._share_error: str = ""
        self._vdd_error: str = ""
        self._seen_approvals: set[str] = set()
        self._last_share_prompt_id: Any = None
        self._last_vdd_prompt_id: Any = None
        self._shared_sessions: list[dict[str, Any]] = []
        self._route2_sessions: list[dict[str, Any]] = []
        self._exit_in_progress = False
        self._monitor_visible_sent: bool | None = None
        # Explicit route state: fixed three-item route dropdown, isolated/shared window list.
        self._route: str | None = None
        self._available_routes: dict[str, bool] = {r: False for r, _ in ROUTE_LABELS}
        self._shared_window_id: str | None = None
        self._shared_active_id: str | None = None
        self._shared_last_actions: dict[str, Any] = {}
        self._vdd_session_id: str | None = None
        self._isolated_windows: list[tuple[int, str, bool]] = []
        self._isolated_active_hwnd: int = 0
        self._viewer_target_key: str | None = "__unset__"
        self._latest_frames: dict[str, tuple[dict[str, Any], bytes]] = {}
        self._resolution = "1080p"
        self._fps_cap = float(PREVIEW_FPS_CAPS[1])
        self._tray_color = ""
        self._updating_ui = False
        self._last_frame_meta: dict[str, Any] = {}
        self._frame_times: deque[float] = deque(maxlen=240)
        self._picture_times: deque[float] = deque(maxlen=240)
        self._degraded_hwnds: set[int] = set()
        self._info_widths_applied = False
        self._last_fresh_seq: Any = None
        self._last_fresh_at: float = 0.0
        self._last_decoded_seq: Any = None
        self._last_displayed_frame_seq: Any = None
        # Observability counters (received/new-picture/decoded/painted).
        self._received_total: int = 0
        self._decoded_total: int = 0
        self._painted_total: int = 0
        self._decoded_times: deque[float] = deque(maxlen=240)
        self._painted_times: deque[float] = deque(maxlen=240)
        self._window_signature: tuple[Any, ...] = ()
        self._selected_window_hwnd: int = 0
        self._decoder: FrameDecoder | None = FrameDecoder(self)
        if self._decoder is not None:
            self._decoder.decoded.connect(self._on_decoded)

        self.setWindowTitle("IsolCUA 隔离桌面监控")
        self.resize(1380, 840)
        self.setMinimumSize(820, 560)
        self.setStyleSheet(
            """
            QMainWindow { background:#0b1018; }
            QFrame#toolbar { background:#111827; border-bottom:1px solid #1f2937; }
            QLabel { color:#e5e7eb; font-size:13px; }
            QLabel#statusLabel { font-weight:600; }
            QLabel#fpsLabel { color:#9ca3af; font-size:12px; }
            QPushButton { background:#1f2937; color:#e5e7eb; border:1px solid #374151; border-radius:6px; padding:6px 12px; font-size:13px; }
            QPushButton:hover { background:#273449; }
            QPushButton:pressed { background:#334155; }
            QPushButton:disabled { color:#6b7280; background:#151b26; border-color:#263041; }
            QPushButton#primary { background:#2563eb; border-color:#3b82f6; color:#ffffff; font-weight:600; }
            QPushButton#primary:hover { background:#1d4ed8; }
            QComboBox { background:#1f2937; color:#e5e7eb; border:1px solid #374151; border-radius:6px; padding:5px 10px; min-width:78px; font-size:13px; }
            QComboBox QAbstractItemView { background:#111827; color:#e5e7eb; selection-background-color:#2563eb; }
            """
        )
        central = QWidget(self)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        toolbar = QFrame(central)
        toolbar.setObjectName("toolbar")
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(12, 8, 12, 8)
        bar.setSpacing(8)

        # Status and approval stay on the left; the FPS info cluster lives on the right
        # next to the other controls, with fixed widths so changing digits never move
        # anything else on the toolbar.
        self.dot = QLabel("●", toolbar)
        self.dot.setFixedWidth(16)
        self.dot.setStyleSheet("font-size:15px; color:#6b7280;")
        bar.addWidget(self.dot)

        self.status_label = ElidedStatusLabel("正在连接…", toolbar)
        self.status_label.setObjectName("statusLabel")
        bar.addWidget(self.status_label)

        self.allow_btn = QPushButton("允许", toolbar)
        self.allow_btn.setObjectName("primary")
        self.allow_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.allow_btn.clicked.connect(self._on_allow)
        bar.addWidget(self.allow_btn)

        self.deny_btn = QPushButton("拒绝", toolbar)
        self.deny_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.deny_btn.clicked.connect(self._on_deny)
        bar.addWidget(self.deny_btn)

        # Shared real-desktop window controls (user-only approval/recall).
        self.share_allow_btn = QPushButton("允许共享", toolbar)
        self.share_allow_btn.setObjectName("primary")
        self.share_allow_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.share_allow_btn.setToolTip("允许 AI 在后台借用这个真实桌面窗口（不激活、不动键鼠）")
        self.share_allow_btn.clicked.connect(self._on_share_allow)
        self.share_allow_btn.setVisible(False)
        bar.addWidget(self.share_allow_btn)

        self.share_deny_btn = QPushButton("拒绝共享", toolbar)
        self.share_deny_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.share_deny_btn.clicked.connect(self._on_share_deny)
        self.share_deny_btn.setVisible(False)
        bar.addWidget(self.share_deny_btn)

        self.share_revoke_btn = QPushButton("收回共享", toolbar)
        self.share_revoke_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.share_revoke_btn.clicked.connect(self._on_share_revoke)
        self.share_revoke_btn.setVisible(False)
        bar.addWidget(self.share_revoke_btn)

        # Virtual-desktop (Route 3) permission/migration controls.
        self.vdd_allow_btn = QPushButton("允许使用虚拟桌面", toolbar)
        self.vdd_allow_btn.setObjectName("primary")
        self.vdd_allow_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vdd_allow_btn.setToolTip("允许 AI 使用虚拟桌面（整屏观察/操作）")
        self.vdd_allow_btn.clicked.connect(self._on_vdd_allow)
        self.vdd_allow_btn.setVisible(False)
        bar.addWidget(self.vdd_allow_btn)

        self.vdd_deny_btn = QPushButton("拒绝虚拟桌面", toolbar)
        self.vdd_deny_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vdd_deny_btn.clicked.connect(self._on_vdd_deny)
        self.vdd_deny_btn.setVisible(False)
        bar.addWidget(self.vdd_deny_btn)

        self.vdd_revoke_btn = QPushButton("收回虚拟桌面", toolbar)
        self.vdd_revoke_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vdd_revoke_btn.clicked.connect(self._on_vdd_revoke)
        self.vdd_revoke_btn.setVisible(False)
        bar.addWidget(self.vdd_revoke_btn)

        # Return one migrated window to its original physical position (session stays active).
        self.vdd_return_label = QLabel("返还窗口", toolbar)
        self.vdd_return_label.setToolTip("选择要返还到物理桌面的已迁入窗口")
        self.vdd_return_label.setVisible(False)
        bar.addWidget(self.vdd_return_label)

        self.vdd_return_combo = QComboBox(toolbar)
        self.vdd_return_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vdd_return_combo.setFixedWidth(150)
        self.vdd_return_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.vdd_return_combo.setToolTip("虚拟桌面VDD中由 AI 迁入的窗口（不含 AI 启动的窗口）")
        self.vdd_return_combo.addItem("暂无迁入窗口", "")
        self.vdd_return_combo.setVisible(False)
        bar.addWidget(self.vdd_return_combo)

        self.vdd_return_btn = QPushButton("返还所选窗口", toolbar)
        self.vdd_return_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vdd_return_btn.setToolTip("把所选窗口还原到原来的物理桌面位置；虚拟桌面会话保持开启")
        self.vdd_return_btn.clicked.connect(self._on_vdd_return_selected)
        self.vdd_return_btn.setVisible(False)
        bar.addWidget(self.vdd_return_btn)

        self.share_error_label = QLabel("", toolbar)
        self.share_error_label.setObjectName("shareError")
        self.share_error_label.setStyleSheet(
            "color:#fecaca; background:#7f1d1d; border:1px solid #ef4444; border-radius:6px; "
            "padding:3px 8px; font-size:12px;"
        )
        self.share_error_label.setMaximumWidth(280)
        self.share_error_label.setVisible(False)
        bar.addWidget(self.share_error_label)

        self.source_label = QLabel("画面路线", toolbar)
        self._source_tooltip = (
            "画面路线：隔离桌面 / 共享桌面 / 虚拟桌面VDD。只切换监控预览，不改变 AI 会话或权限。"
        )
        self.source_label.setToolTip(self._source_tooltip)
        bar.addWidget(self.source_label)
        self.source_combo = QComboBox(toolbar)
        self.source_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._source_model = QStandardItemModel(self.source_combo)
        for route, label in ROUTE_LABELS:
            item = QStandardItem(label)
            item.setData(route, Qt.ItemDataRole.UserRole)
            item.setEnabled(False)
            self._source_model.appendRow(item)
        self.source_combo.setModel(self._source_model)
        # Fixed width sized for the longest label ("虚拟桌面VDD") so the toolbar never shifts.
        self.source_combo.setFixedWidth(
            max(180, self.source_combo.fontMetrics().horizontalAdvance("虚拟桌面VDD") + 64)
        )
        self.source_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.source_combo.setToolTip(self._source_tooltip)
        self.source_combo.activated.connect(self._on_source_activated)
        bar.addWidget(self.source_combo)

        bar.addStretch(1)

        self.window_label = QLabel("窗口", toolbar)
        self.window_label.setToolTip("隔离桌面中的窗口：选择即可切换并把最小化的窗口还原到前台")
        bar.addWidget(self.window_label)

        self.window_combo = QComboBox(toolbar)
        self.window_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # Fixed width: a long window title must not resize the toolbar.
        self.window_combo.setFixedWidth(150)
        self.window_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.window_combo.setToolTip("隔离桌面中的窗口：选择即可切换并把最小化的窗口还原到前台")
        self.window_combo.activated.connect(self._on_window_activated)
        self.window_combo.addItem("暂无窗口", 0)
        bar.addWidget(self.window_combo)

        self.fps_label = QLabel("", toolbar)
        self.fps_label.setObjectName("fpsLabel")
        self.fps_label.setToolTip("帧率：最近 1 秒收到的帧数；新画面：其中画面真正发生变化的帧数")
        bar.addWidget(self.fps_label)

        self.stale_label = QLabel("", toolbar)
        self.stale_label.setObjectName("fpsLabel")
        self.stale_label.setToolTip("超过 2 秒没有收到新帧时显示（渲染卡住或画面静止）")
        self.stale_label.setVisible(False)
        bar.addWidget(self.stale_label)

        self.degraded_label = QLabel("", toolbar)
        self.degraded_label.setObjectName("fpsLabel")
        self.degraded_label.setToolTip("采集失败或被隔离、沿用上一张有效画面的窗口数量（画面中有橙色描边）")
        self.degraded_label.setVisible(False)
        bar.addWidget(self.degraded_label)

        self.takeover_btn = QPushButton("接管控制", toolbar)
        self.takeover_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.takeover_btn.clicked.connect(self._on_takeover)
        bar.addWidget(self.takeover_btn)

        self.fps_combo = QComboBox(toolbar)
        self.fps_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.fps_combo.setToolTip("预览目标帧率上限（30/10/5）。实际帧率仍受隐藏桌面/共享窗口的渲染与抓取速度限制。")
        for cap in PREVIEW_FPS_CAPS:
            self.fps_combo.addItem(f"{cap} fps", float(cap))
        self.fps_combo.currentIndexChanged.connect(self._on_fps_changed)
        bar.addWidget(self.fps_combo)

        self.resolution_combo = QComboBox(toolbar)
        self.resolution_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.resolution_combo.setToolTip("预览分辨率（默认 1080p，可选择更低档位）")
        for name, label in (("1080p", "1080p"), ("720p", "720p"), ("480p", "480p")):
            self.resolution_combo.addItem(label, name)
        self.resolution_combo.currentIndexChanged.connect(self._on_resolution_changed)
        bar.addWidget(self.resolution_combo)

        self.diag_btn: QPushButton | None = None
        if self.debug:
            self.diag_btn = QPushButton("诊断", toolbar)
            self.diag_btn.setCheckable(True)
            self.diag_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.diag_btn.toggled.connect(lambda checked: self.video.set_diag_visible(checked))
            bar.addWidget(self.diag_btn)

        root.addWidget(toolbar)

        video_frame = QFrame(central)
        video_layout = QVBoxLayout(video_frame)
        video_layout.setContentsMargins(10, 10, 10, 0)
        self.video = VideoWidget(video_frame)
        self.video.input_message.connect(self._on_input_message)
        self.video.frame_painted.connect(self._on_video_painted)
        video_layout.addWidget(self.video, 1)
        grip_row = QHBoxLayout()
        grip_row.setContentsMargins(0, 0, 0, 0)
        grip_row.addStretch(1)
        grip = QSizeGrip(video_frame)
        grip.setFixedSize(18, 18)
        grip_row.addWidget(grip)
        video_layout.addLayout(grip_row)
        root.addWidget(video_frame, 1)
        self.setCentralWidget(central)

        # ---- System tray ----
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(_make_icon("#6b7280"))
        self._tray_color = "#6b7280"
        self.tray.setToolTip("IsolCUA 隔离桌面监控")
        self.tray_menu = QMenu(self)
        self.tray_show_action = QAction("打开监控窗口", self)
        self.tray_show_action.triggered.connect(self.show_monitor)
        self.tray_menu.addAction(self.tray_show_action)
        self.tray_menu.addSeparator()
        self.tray_allow_action = QAction("允许 AI 控制", self)
        self.tray_allow_action.triggered.connect(self._on_allow)
        self.tray_menu.addAction(self.tray_allow_action)
        self.tray_deny_action = QAction("拒绝 AI 请求", self)
        self.tray_deny_action.triggered.connect(self._on_deny)
        self.tray_menu.addAction(self.tray_deny_action)
        self.tray_takeover_action = QAction("接管控制", self)
        self.tray_takeover_action.triggered.connect(self._on_takeover)
        self.tray_menu.addAction(self.tray_takeover_action)
        self.resolution_menu = QMenu("预览分辨率", self)
        self._resolution_actions: dict[str, QAction] = {}
        for name in ("1080p", "720p", "480p"):
            action = QAction(name, self)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, value=name: self._request_resolution(value))
            self.resolution_menu.addAction(action)
            self._resolution_actions[name] = action
        self.tray_menu.addMenu(self.resolution_menu)
        self.fps_menu = QMenu("帧率上限", self)
        self._fps_actions: dict[int, QAction] = {}
        for cap in PREVIEW_FPS_CAPS:
            action = QAction(f"{cap} fps", self)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, value=cap: self._request_fps(float(value)))
            self.fps_menu.addAction(action)
            self._fps_actions[cap] = action
        self.tray_menu.addMenu(self.fps_menu)
        self.tray_menu.addSeparator()
        self.tray_exit_action = QAction("退出", self)
        self.tray_exit_action.triggered.connect(self._on_tray_exit)
        self.tray_menu.addAction(self.tray_exit_action)
        self.tray_menu.aboutToShow.connect(self._update_tray_menu)
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

        # ---- Client signals ----
        self.client.state_received.connect(self._on_state)
        self.client.frame_received.connect(self._on_frame)
        self.client.input_error.connect(self._on_input_error)
        self.client.control_error.connect(self._on_input_error)
        self.client.action_result.connect(self._on_action_result)
        self.client.connection_changed.connect(self._on_connection_changed)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(200)
        self._tick_timer.timeout.connect(self._tick)
        self._tick_timer.start()
        self._update_controls()

    # ------------------------------------------------------------------ helpers
    def _finish_quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._tick_timer.stop()
        if self._decoder is not None:
            try:
                self._decoder.stop()
            except Exception:
                pass
        try:
            self.client.close()
        except Exception:
            pass
        try:
            self.tray.hide()
        except Exception:
            pass
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _set_tray_state(self, color: str, tooltip: str) -> None:
        if color != self._tray_color:
            self._tray_color = color
            self.tray.setIcon(_make_icon(color))
        self.tray.setToolTip(tooltip)

    def _set_dot(self, color: str) -> None:
        self.dot.setStyleSheet(f"font-size:15px; color:{color};")

    def _remaining_text(self, deadline: float | None) -> str:
        if deadline is None:
            return ""
        remaining = max(0.0, deadline - time.monotonic())
        return f"{int(math.ceil(remaining))}s"

    def _refresh_status_text(self) -> None:
        if not self._connected and not self._status:
            text = "正在连接…"
            self.status_label.setText(text)
            self.status_label.setToolTip("")
            self._set_dot("#6b7280")
            self._set_tray_state("#6b7280", "隔离桌面 · 连接中")
            return
        state = str(self._status.get("state") or "idle")
        if not self._connected:
            self.status_label.setText("连接中断，正在重连…")
            self.status_label.setToolTip("")
            self._set_dot("#ef4444")
            self._set_tray_state("#ef4444", "隔离桌面 · 连接中断")
            return
        tooltip = ""
        if (
            self._share_action_pending is not None
            or self._vdd_action_pending is not None
            or (isinstance(self._shared_approval, dict) and self._shared_approval.get("state") == "approving")
            or (isinstance(self._vdd_approval, dict) and self._vdd_approval.get("state") == "approving")
        ):
            action = self._share_action_pending or self._vdd_action_pending or {}
            act_name = str(action.get("action") or "")
            approval_running = any(
                isinstance(a, dict) and a.get("state") == "approving"
                for a in (self._shared_approval, self._vdd_approval)
            )
            if act_name in {"deny_share", "deny_vdd"}:
                text = "正在取消申请…"
            elif action.get("acknowledged") or approval_running:
                text = "正在共享…"
            else:
                text = "正在准备共享…"
            tooltip = "已收到点击并立即确认；正在后台完成共享准备（窗口迁移/虚拟桌面采集/日志），完成后自动切换画面。"
            color, tray_color = "#60a5fa", "#3b82f6"
        elif self._shared_pending is not None:
            req = self._shared_pending
            title = str(req.get("title") or req.get("exe") or "窗口")
            short = self.status_label.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 200)
            scope_text = "仅观察" if str(req.get("scope")) != "interact" else "后台输入"
            reason = str(req.get("reason") or "").strip()
            countdown = self._remaining_text(self._shared_pending_deadline)
            text = f"AI 申请共享窗口：{short}（{scope_text}）"
            if countdown:
                text += f" · {countdown} 后自动允许"
            tooltip = f"AI 申请在后台借用真实桌面窗口：{title}（{req.get('exe')}，PID {req.get('pid')}，{scope_text}）"
            if reason:
                tooltip += f"\n理由：{reason}"
            tooltip += "\n倒计时结束后将自动允许；点击“拒绝共享”可取消。"
            tooltip += "\n路线 2 共享桌面（PrintWindow 直抓）：窗口留在你的桌面上；允许后 AI 不激活窗口、不动键鼠，你一碰窗口它就让位。"
            tooltip += "\n路线 2 已知限制：被遮挡的 Chromium/视频可能停止刷新、GPU/DRM 表面可能抓不到、Qt 自绘应用后台输入未验证。"
            color, tray_color = "#60a5fa", "#3b82f6"
        elif self._vdd_pending is not None:
            req = self._vdd_pending
            kind = str(req.get("kind") or "virtual_desktop")
            scope_text = "仅观察" if str(req.get("scope")) != "interact" else "后台输入"
            reason = str(req.get("reason") or "").strip()
            countdown = self._remaining_text(self._vdd_pending_deadline)
            if kind == "attach_window":
                title = str(req.get("title") or req.get("exe") or "窗口")
                short = self.status_label.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 180)
                text = f"AI 申请把窗口迁入虚拟桌面VDD：{short}（{scope_text}）"
                tooltip = (
                    f"AI 申请把已有窗口迁入已授权的虚拟桌面VDD：{title}（{req.get('exe')}，PID {req.get('pid')}，{scope_text}）"
                    "\n允许后该窗口会被临时移到虚拟显示器（VDD）并记录还原信息；收回虚拟桌面VDD/退出时自动还原到原来的物理屏位置。"
                    "\n倒计时结束后将自动允许；点击“拒绝虚拟桌面”可取消。"
                )
            else:
                title = str(req.get("title") or "").strip()
                windows = req.get("windows") if isinstance(req.get("windows"), list) else []
                window_items = [item for item in windows if isinstance(item, dict)]
                try:
                    window_count = int(req.get("window_count") or len(window_items) or (1 if str(req.get("window_id") or "") else 0))
                except (TypeError, ValueError):
                    window_count = len(window_items)
                if window_count > 1:
                    names = [str(item.get("title") or item.get("window_id") or "窗口").strip() for item in window_items]
                    summary = "、".join(names[:3]) + ("…" if len(names) > 3 else "")
                    brief = f"{window_count} 个窗口（{summary}）"
                    suffix = f"：{self.status_label.fontMetrics().elidedText(brief, Qt.TextElideMode.ElideRight, 160)}"
                else:
                    suffix = f"：{self.status_label.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 140)}" if title else ""
                text = f"AI 申请使用虚拟桌面VDD（整屏共享，{scope_text}）{suffix}"
                tooltip = (
                    "AI 申请使用虚拟桌面VDD权限（路线 3，虚拟显示器 VDD，非 Windows 任务视图虚拟桌面）："
                    "共享整个虚拟显示器画面（整屏采集，含同一应用的弹窗/菜单/对话框）。"
                    "\n只共享虚拟显示器，绝不抓取主屏；批准后整个虚拟桌面VDD是 AI 的授权工作区（虚拟桌面上的非 shell 窗口均可观察和接收 posted 输入），迁入的窗口会在释放/收回时还原。"
                )
                if window_count > 1:
                    lines = [f"允许后会把以下 {window_count} 个窗口临时迁入虚拟显示器，释放/收回时自动还原："]
                    for item in window_items[:12]:
                        lines.append(
                            f"· {item.get('title') or item.get('window_id') or '窗口'}"
                            f"（{item.get('exe') or '未知程序'}，PID {item.get('pid') or 0}，{item.get('window_id') or ''}）"
                        )
                    if len(window_items) > 12:
                        lines.append(f"… 共 {window_count} 个窗口")
                    tooltip += "\n" + "\n".join(lines)
                elif title:
                    tooltip += "\n允许后会把指定窗口临时迁入虚拟显示器，释放/收回时自动还原。"
                tooltip += "\n虚拟显示器不是输入隔离，输入仍由 AI 后台通道发送。"
            if countdown:
                text += f" · {countdown} 后自动允许"
            if reason:
                tooltip += f"\n理由：{reason}"
            color, tray_color = "#60a5fa", "#3b82f6"
        elif self._route == ROUTE_ISOLATED:
            if self._owner == "ai":
                text = "AI 控制中"
                color, tray_color = "#f59e0b", "#f59e0b"
            elif self._pending is not None:
                reason = str(self._pending.get("reason") or "").strip()
                countdown = self._remaining_text(self._pending_deadline)
                if reason:
                    short = self.status_label.fontMetrics().elidedText(reason, Qt.TextElideMode.ElideRight, 280)
                    text = f"AI 申请控制：{short} · {countdown} 后自动允许"
                    tooltip = f"AI 申请控制：{reason}\n倒计时结束后将允许 AI 控制；点击“拒绝”或在画面中操作可保持你的控制。"
                else:
                    text = f"AI 申请控制 · {countdown} 后自动允许"
                    tooltip = "倒计时结束后将允许 AI 控制；点击“拒绝”或在画面中操作可保持你的控制。"
                color, tray_color = "#60a5fa", "#3b82f6"
            elif state == "paused":
                text = "隔离桌面已暂停"
                color, tray_color = "#94a3b8", "#94a3b8"
            elif state in {"stopped", "stopping"}:
                text = "隔离桌面已关闭"
                color, tray_color = "#6b7280", "#6b7280"
            elif state == "failed":
                text = "隔离桌面不可用"
                color, tray_color = "#ef4444", "#ef4444"
            elif state == "starting":
                text = "正在启动隔离桌面…"
                color, tray_color = "#f59e0b", "#f59e0b"
            elif state == "idle":
                text = "隔离桌面未启动"
                color, tray_color = "#6b7280", "#6b7280"
            else:
                text = (
                    "你在控制 · AI 未控制桌面"
                    if self._status.get("control", {}).get("last_end_reason") in {"takeover", "released"}
                    else "你在控制"
                )
                color, tray_color = "#34d399", "#10b981"
        elif self._route == ROUTE_SHARED:
            sessions = self._route2_sessions
            if not sessions:
                text = "共享桌面：暂无共享窗口"
                color, tray_color = "#6b7280", "#6b7280"
            else:
                yielded = any(str(s.get("state")) == "yielded" for s in sessions)
                text = f"共享桌面：共享中 {len(sessions)}" + ("（AI 已让位）" if yielded else "")
                color, tray_color = ("#f59e0b", "#f59e0b") if yielded else ("#34d399", "#10b981")
                tooltip = "共享桌面（路线 2，窗口级只读观察）：窗口留在你的桌面上，AI 不激活、不动键鼠。"
        elif self._route == ROUTE_VDD:
            sessions = self._vdd_sessions
            if not sessions:
                text = "虚拟桌面VDD：暂无会话"
                color, tray_color = "#6b7280", "#6b7280"
            else:
                yielded = any(str(s.get("state")) == "yielded" for s in sessions)
                waiting = self._current_source_key() not in self._latest_frames
                text = f"虚拟桌面VDD：共享中 {len(sessions)}"
                if yielded:
                    text += "（AI 已让位）"
                if waiting:
                    text += " · 等待画面…"
                color = "#f59e0b" if (yielded or waiting) else "#34d399"
                tray_color = "#f59e0b" if (yielded or waiting) else "#10b981"
                tooltip = "虚拟桌面VDD（路线 3，虚拟显示器 VDD 整屏共享，只读观察）。"
        else:
            tooltip = "当前没有可用的画面路线：请启动隔离桌面、申请共享窗口或虚拟桌面VDD。"
            if state == "starting":
                text = "正在启动隔离桌面…"
                color, tray_color = "#f59e0b", "#f59e0b"
            elif state == "failed":
                text = "隔离桌面不可用"
                color, tray_color = "#ef4444", "#ef4444"
            elif state == "idle":
                text = "隔离桌面未启动"
                color, tray_color = "#6b7280", "#6b7280"
            else:
                text = "暂无可用画面"
                color, tray_color = "#6b7280", "#6b7280"
        self.status_label.setText(text)
        self.status_label.setToolTip(tooltip)
        self._set_dot(color)
        self._set_tray_state(tray_color, f"IsolCUA 隔离桌面监控 · {text}")

    def _update_controls(self) -> None:
        state = str(self._status.get("state") or "idle")
        running = state in {"running", "paused"}
        pending_visible = self._pending is not None and self._owner != "ai" and running
        self.allow_btn.setVisible(pending_visible)
        self.deny_btn.setVisible(pending_visible)
        self.takeover_btn.setVisible(self._owner == "ai" and running)
        self.takeover_btn.setEnabled(running)
        share_pending = self._shared_pending is not None
        share_busy = (
            self._share_action_pending is not None
            or (isinstance(self._shared_approval, dict) and self._shared_approval.get("state") == "approving")
        )
        self.share_allow_btn.setVisible(share_pending)
        self.share_allow_btn.setEnabled(share_pending and not share_busy)
        self.share_allow_btn.setText(
            "正在共享…"
            if share_busy and not (self._share_action_pending or {}).get("action") == "deny_share"
            else "允许共享"
        )
        self.share_deny_btn.setVisible(share_pending)
        self.share_deny_btn.setEnabled(share_pending and not share_busy)
        self.share_revoke_btn.setVisible(bool(self._shared_sessions))
        self.share_revoke_btn.setEnabled(bool(self._shared_sessions))
        if self._shared_sessions:
            self.share_revoke_btn.setToolTip(
                "当前共享：" + "，".join(str(s.get("title") or s.get("exe") or s.get("share_id")) for s in self._shared_sessions)
                + "。点击立即收回全部共享窗口。"
            )
        vdd_pending = self._vdd_pending is not None
        vdd_busy = (
            self._vdd_action_pending is not None
            or (isinstance(self._vdd_approval, dict) and self._vdd_approval.get("state") == "approving")
        )
        vdd_kind = str((self._vdd_pending or {}).get("kind") or "virtual_desktop")
        self.vdd_allow_btn.setVisible(vdd_pending)
        self.vdd_allow_btn.setEnabled(vdd_pending and not vdd_busy)
        self.vdd_allow_btn.setText(
            ("正在共享…" if vdd_kind == "virtual_desktop" else "正在迁移…")
            if vdd_busy and not (self._vdd_action_pending or {}).get("action") == "deny_vdd"
            else ("允许使用虚拟桌面" if vdd_kind == "virtual_desktop" else "允许迁入窗口")
        )
        self.vdd_deny_btn.setVisible(vdd_pending)
        self.vdd_deny_btn.setEnabled(vdd_pending and not vdd_busy)
        self.vdd_revoke_btn.setVisible(bool(self._vdd_sessions))
        self.vdd_revoke_btn.setEnabled(bool(self._vdd_sessions))
        if self._vdd_sessions:
            self.vdd_revoke_btn.setToolTip("当前虚拟桌面VDD会话：" + "，".join(str(s.get("session_id") or s.get("share_id")) for s in self._vdd_sessions) + "。点击立即收回虚拟桌面（还原迁入窗口）。")
        vdd_return_visible = bool(self._vdd_sessions)
        self.vdd_return_label.setVisible(vdd_return_visible)
        self.vdd_return_combo.setVisible(vdd_return_visible)
        self.vdd_return_btn.setVisible(vdd_return_visible)
        self._sync_vdd_return_controls(visible=vdd_return_visible, busy=vdd_busy)
        if self._share_error or self._vdd_error:
            err_text = self._share_error or self._vdd_error
            short = err_text if len(err_text) <= 36 else err_text[:35] + "…"
            self.share_error_label.setText(f"共享失败：{short}")
            self.share_error_label.setToolTip(err_text)
            self.share_error_label.setVisible(True)
        else:
            self.share_error_label.setVisible(False)
            self.share_error_label.setText("")
        has_sources = bool(self._shared_sessions) or bool(self._vdd_sessions)
        # Fixed three-route selector is always present; unavailable routes are disabled items.
        self.source_label.setVisible(True)
        self.source_combo.setVisible(True)
        self._sync_route_combo_state()
        # Shared/VDD previews also honour the FPS cap and resolution presets, so these
        # controls must work even when the hidden-desktop session is idle.
        preview_adjustable = running or has_sources
        self.fps_combo.setEnabled(preview_adjustable)
        self.fps_combo.blockSignals(True)
        fps_idx = self.fps_combo.findData(float(self._fps_cap))
        if fps_idx >= 0:
            self.fps_combo.setCurrentIndex(fps_idx)
        else:
            # Non-preset value from env/settings: show the nearest supported cap.
            nearest = min(PREVIEW_FPS_CAPS, key=lambda cap: abs(float(cap) - float(self._fps_cap)))
            fps_idx = self.fps_combo.findData(float(nearest))
            if fps_idx >= 0:
                self.fps_combo.setCurrentIndex(fps_idx)
        self.fps_combo.blockSignals(False)
        self.resolution_combo.setEnabled(preview_adjustable)
        self.resolution_combo.blockSignals(True)
        idx = self.resolution_combo.findData(self._resolution)
        if idx >= 0:
            self.resolution_combo.setCurrentIndex(idx)
        self.resolution_combo.blockSignals(False)
        self._sync_window_combo()
        show_window_controls = self._route in {ROUTE_ISOLATED, ROUTE_SHARED}
        self.window_label.setVisible(show_window_controls)
        self.window_combo.setVisible(show_window_controls)
        if self._route == ROUTE_ISOLATED:
            has_window = bool(self._isolated_windows)
            self.window_combo.setEnabled(running and self._owner == "user" and has_window)
            tip = "隔离桌面中的窗口：选择即可切换并把最小化的窗口还原到前台"
        elif self._route == ROUTE_SHARED:
            self.window_combo.setEnabled(bool(self._route2_sessions))
            tip = "共享桌面窗口：选择要显示的已共享窗口（只读观察）"
        else:
            self.window_combo.setEnabled(False)
            tip = ""
        if show_window_controls and tip:
            self.window_label.setToolTip(tip)
            self.window_combo.setToolTip(tip)
        for name, action in self._resolution_actions.items():
            action.setChecked(name == self._resolution)
            action.setEnabled(preview_adjustable)
        for cap, action in self._fps_actions.items():
            action.setChecked(abs(float(cap) - float(self._fps_cap)) < 0.01)
            action.setEnabled(preview_adjustable)
        is_isolated = self._route == ROUTE_ISOLATED
        self.video.set_control_state(
            user_control=running and self._owner == "user" and is_isolated,
            show_ai_pointer=((running and self._owner == "ai") if is_isolated else has_sources),
        )
        self._update_source_tooltip()

    def _update_source_tooltip(self) -> None:
        if self._route == ROUTE_ISOLATED:
            self.source_combo.setToolTip("当前显示：隔离桌面（路线 1，可接管交互）")
            return
        if self._route == ROUTE_SHARED:
            sid = self._shared_window_id
            session = next((s for s in self._route2_sessions if self._session_share_id(s) == sid), None)
            if session is None:
                self.source_combo.setToolTip("当前显示：共享桌面（暂无可显示的共享窗口）")
                return
            title = str(session.get("title") or session.get("exe") or sid or "共享窗口")
            scope = "后台输入" if str(session.get("scope")) == "interact" else "仅观察"
            state = str(session.get("state") or "")
            reason = str(session.get("state_reason") or "")
            state_text = "AI 处理中" if state == "active" else ("AI 已让位" if state == "yielded" else state)
            if reason:
                state_text += f"（{reason}）"
            extra = ""
            backend = str(session.get("capture_backend") or "")
            extra += f" · 路线 2 共享桌面{('·' + backend) if backend else ''}"
            fallback = str(session.get("fallback_reason") or "").strip()
            if fallback:
                extra += f" · 已回退：{fallback}"
            latest = self._latest_frames.get(f"shared:{sid}")
            if latest is not None and bool(latest[0].get("occluded")):
                extra += " · 被其他窗口遮挡"
            self.source_combo.setToolTip(f"当前显示：共享桌面 · {sid}：{title} · {scope} · {state_text}{extra}（只读观察）")
            return
        if self._route == ROUTE_VDD:
            sid = self._vdd_session_id
            session = next((s for s in self._vdd_sessions if self._session_share_id(s) == sid), None)
            title = str((session or {}).get("title") or "虚拟桌面VDD（整屏共享）")
            scope = "后台输入" if str((session or {}).get("scope")) == "interact" else "仅观察"
            state = str((session or {}).get("state") or "")
            reason = str((session or {}).get("state_reason") or "")
            state_text = "AI 处理中" if state == "active" else ("AI 已让位" if state == "yielded" else (state or "等待会话"))
            if reason:
                state_text += f"（{reason}）"
            backend = str((session or {}).get("capture_backend") or "")
            extra = f" · 路线 3 虚拟桌面VDD·整屏共享{('·' + backend) if backend else ''}"
            self.source_combo.setToolTip(f"当前显示：虚拟桌面VDD · {title} · {scope} · {state_text}{extra}（整屏只读观察）")
            return
        self.source_combo.setToolTip(self._source_tooltip + " 当前没有可用的画面路线。")

    def _update_tray_menu(self) -> None:
        pending = self._pending is not None and self._owner != "ai"
        self.tray_allow_action.setVisible(pending)
        self.tray_deny_action.setVisible(pending)
        self.tray_takeover_action.setVisible(self._owner == "ai")
        self.tray_allow_action.setEnabled(pending)
        self.tray_deny_action.setEnabled(pending)

    def _update_fps_label(self) -> None:
        now = time.monotonic()
        while self._frame_times and now - self._frame_times[0] > 1.0:
            self._frame_times.popleft()
        while self._picture_times and now - self._picture_times[0] > 1.0:
            self._picture_times.popleft()
        if not self._connected:
            self.fps_label.setText("帧率 -- · 新画面 --")
        else:
            self.fps_label.setText(
                f"帧率 {len(self._frame_times):.1f} · 新画面 {len(self._picture_times):.1f} fps"
            )
        # Frames are never reused: when the renderer produces nothing, the picture is
        # simply held. Say so instead of looking frozen.
        idle = now - self._last_fresh_at if self._last_fresh_at else None
        stale_text = f"画面未更新 {int(idle)}s" if idle is not None and idle >= STALE_PICTURE_SECONDS else ""
        self.stale_label.setText(stale_text)
        self.stale_label.setVisible(bool(stale_text))
        degraded_text = f"降级 {len(self._degraded_hwnds)} 窗口" if self._degraded_hwnds else ""
        self.degraded_label.setText(degraded_text)
        self.degraded_label.setToolTip(
            "可见窗口采集失败或被隔离时沿用上一张有效位图，画面会继续更新（当前不可见窗口会显示在画面上用网格色块标注）"
        )
        self.degraded_label.setVisible(bool(degraded_text))

    def _apply_fixed_info_widths(self) -> None:
        """Size the info labels once from the real (polished) font so text never resizes them."""
        for label, sample in (
            (self.fps_label, "帧率 00.0 · 新画面 00.0 fps"),
            (self.stale_label, "画面未更新 000s"),
            (self.degraded_label, "降级 00 窗口"),
        ):
            width = label.fontMetrics().horizontalAdvance(sample) + 16
            label.setFixedWidth(width)

    def _tick(self) -> None:
        self._refresh_status_text()
        self._update_fps_label()

    # ------------------------------------------------------------------ route / window helpers
    @staticmethod
    def _is_vdd_session_dict(session: dict[str, Any]) -> bool:
        return (
            str(session.get("route") or "") == "shared-vdd"
            or str(session.get("share_mode") or "") == "virtual-display"
            or bool(session.get("virtual_display"))
        )

    @staticmethod
    def _session_share_id(session: dict[str, Any]) -> str:
        return str(session.get("share_id") or session.get("session_id") or "")

    def _current_source_key(self) -> str | None:
        if self._route == ROUTE_ISOLATED:
            return "desktop"
        if self._route == ROUTE_SHARED and self._shared_window_id:
            return f"shared:{self._shared_window_id}"
        if self._route == ROUTE_VDD and self._vdd_session_id:
            return f"shared:{self._vdd_session_id}"
        return None

    @staticmethod
    def _source_to_key(source: str) -> str:
        return "desktop" if source in {"desktop", ROUTE_ISOLATED} else f"shared:{source}"

    @classmethod
    def _source_key_for_meta(cls, meta: dict[str, Any]) -> str:
        if str(meta.get("source") or "desktop") == "shared":
            sid = str(meta.get("share_id") or meta.get("session_id") or "")
            return f"shared:{sid}" if sid else ""
        return "desktop"

    def _placeholder_for_route(self) -> str:
        if self._route == ROUTE_ISOLATED:
            return "等待隔离桌面画面…"
        if self._route == ROUTE_SHARED:
            return "等待共享窗口画面…"
        if self._route == ROUTE_VDD:
            return "等待虚拟桌面VDD画面…"
        return "暂无可用画面"

    def _route_availability(self) -> dict[str, bool]:
        state = str(self._status.get("state") or "idle")
        return {
            ROUTE_ISOLATED: state in {"running", "paused"},
            ROUTE_SHARED: bool(self._route2_sessions),
            ROUTE_VDD: bool(self._vdd_sessions),
        }

    def _route_tooltip(self, route: str, available: bool) -> str:
        state = str(self._status.get("state") or "idle")
        if not available:
            if route == ROUTE_ISOLATED:
                if state == "starting":
                    return "隔离桌面：正在启动隔离桌面…（暂不可用）"
                if state == "paused":
                    return "隔离桌面：已暂停"
                if state in {"stopped", "stopping"}:
                    return "隔离桌面：已关闭（不可用）"
                if state == "failed":
                    return "隔离桌面：不可用"
                return "隔离桌面：未启动（不可用）"
            if route == ROUTE_SHARED:
                return "共享桌面：暂无共享窗口（不可用）"
            return "虚拟桌面VDD：无活跃会话（不可用）"
        if route == ROUTE_ISOLATED:
            return "隔离桌面：隐藏桌面 worker 运行中（可接管交互）" if state == "running" else "隔离桌面：已暂停（可查看上一张画面）"
        if route == ROUTE_SHARED:
            return f"共享桌面：{len(self._route2_sessions)} 个已共享窗口（只读观察）"
        return f"虚拟桌面VDD：{len(self._vdd_sessions)} 个会话（整屏共享，只读观察）"

    def _resolve_route_state(self) -> None:
        available = self._route_availability()
        self._available_routes = dict(available)
        if self._route is None or not available.get(self._route):
            self._route = next((route for route, _label in ROUTE_LABELS if available.get(route)), None)

    def _sync_route_combo_state(self) -> None:
        for index, (route, _label) in enumerate(ROUTE_LABELS):
            item = self._source_model.item(index)
            if item is None:
                continue
            available = bool(self._available_routes.get(route))
            item.setEnabled(available)
            item.setToolTip(self._route_tooltip(route, available))
        any_available = any(self._available_routes.values())
        self.source_combo.setEnabled(any_available)
        index = 0
        if self._route is not None:
            index = next((i for i, (route, _label) in enumerate(ROUTE_LABELS) if route == self._route), 0)
        self.source_combo.blockSignals(True)
        self.source_combo.setCurrentIndex(index)
        self.source_combo.blockSignals(False)

    def _update_shared_selection(self) -> None:
        sessions = self._route2_sessions
        ids = [self._session_share_id(s) for s in sessions if self._session_share_id(s)]
        current_actions = {
            self._session_share_id(s): s.get("last_action_at")
            for s in sessions
            if self._session_share_id(s)
        }
        previous = self._shared_last_actions
        changed: list[tuple[float, float, int, str]] = []
        for index, session in enumerate(sessions):
            sid = self._session_share_id(session)
            if not sid:
                continue
            ts = session.get("last_action_at")
            if sid not in previous or previous.get(sid) != ts:
                changed.append(
                    (
                        float(ts) if ts is not None else -1.0,
                        float(session.get("created_at") or 0.0),
                        index,
                        sid,
                    )
                )
        if changed:
            changed.sort(key=lambda item: (item[0], item[1], item[2]))
            chosen = changed[-1][3]
            self._shared_active_id = chosen
            # New share or an AI action on a shared window: follow it. A plain state
            # refresh with unchanged timestamps keeps the user's manual selection.
            self._shared_window_id = chosen
        elif self._shared_window_id not in ids:
            if sessions:
                candidates = []
                for index, session in enumerate(sessions):
                    sid = self._session_share_id(session)
                    if not sid:
                        continue
                    ts = session.get("last_action_at")
                    candidates.append(
                        (
                            float(ts) if ts is not None else -1.0,
                            float(session.get("created_at") or 0.0),
                            index,
                            sid,
                        )
                    )
                if candidates:
                    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
                    chosen = candidates[-1][3]
                    self._shared_active_id = chosen
                    self._shared_window_id = chosen
                else:
                    self._shared_active_id = None
                    self._shared_window_id = None
            else:
                self._shared_active_id = None
                self._shared_window_id = None
        self._shared_last_actions = current_actions

    def _update_vdd_selection(self) -> None:
        ids = [self._session_share_id(s) for s in self._vdd_sessions if self._session_share_id(s)]
        if self._vdd_session_id not in ids:
            self._vdd_session_id = ids[0] if ids else None

    def _window_combo_signature_value(self) -> tuple[Any, ...]:
        if self._route == ROUTE_ISOLATED:
            return (ROUTE_ISOLATED, tuple(self._isolated_windows))
        if self._route == ROUTE_SHARED:
            return (
                ROUTE_SHARED,
                tuple(
                    (
                        self._session_share_id(s),
                        str(s.get("title") or ""),
                        str(s.get("exe") or ""),
                        str(s.get("pid") or ""),
                        str(s.get("state") or ""),
                        str(s.get("state_reason") or ""),
                    )
                    for s in self._route2_sessions
                ),
            )
        return (self._route or "none",)

    def _rebuild_window_combo(self) -> None:
        self.window_combo.blockSignals(True)
        self.window_combo.clear()
        if self._route == ROUTE_ISOLATED:
            entries = self._isolated_windows
            if not entries:
                self.window_combo.addItem("暂无窗口", 0)
            else:
                for index, (hwnd, title, minimized) in enumerate(entries):
                    short = title if len(title) <= 30 else title[:29] + "…"
                    label = f"{short}（已最小化）" if minimized else short
                    self.window_combo.addItem(label, hwnd)
                    self.window_combo.setItemData(index, title, Qt.ItemDataRole.ToolTipRole)
                selected = next(
                    (i for i, (hwnd, _t, _m) in enumerate(entries) if hwnd == self._selected_window_hwnd),
                    0,
                )
                self.window_combo.setCurrentIndex(selected)
        elif self._route == ROUTE_SHARED:
            sessions = self._route2_sessions
            if not sessions:
                self.window_combo.addItem("暂无共享窗口", "")
            else:
                row = 0
                for session in sessions:
                    sid = self._session_share_id(session)
                    if not sid:
                        continue
                    title = str(session.get("title") or session.get("exe") or "共享窗口").strip() or "共享窗口"
                    short = title if len(title) <= 22 else title[:21] + "…"
                    self.window_combo.addItem(f"共享 {row + 1} · {short}", sid)
                    tooltip = (
                        f"共享 {sid} · {title} · {session.get('exe') or ''} "
                        f"(PID {session.get('pid') or ''}) · {session.get('scope') or 'observe'}"
                    )
                    self.window_combo.setItemData(row, tooltip, Qt.ItemDataRole.ToolTipRole)
                    row += 1
                if row == 0:
                    self.window_combo.addItem("暂无共享窗口", "")
        else:
            self.window_combo.addItem("", None)
        self.window_combo.blockSignals(False)

    def _sync_window_combo_selection_index(self) -> None:
        index = -1
        if self._route == ROUTE_ISOLATED:
            index = self.window_combo.findData(int(self._selected_window_hwnd or 0))
        elif self._route == ROUTE_SHARED:
            index = self.window_combo.findData(self._shared_window_id or "")
        if index >= 0:
            self.window_combo.blockSignals(True)
            self.window_combo.setCurrentIndex(index)
            self.window_combo.blockSignals(False)

    def _sync_window_combo(self) -> None:
        signature = self._window_combo_signature_value()
        if signature != self._window_signature:
            self._window_signature = signature
            self._rebuild_window_combo()
        self._sync_window_combo_selection_index()

    def _apply_route_transition(self) -> bool:
        """Switch the displayed route/window source; returns True if the source changed."""
        key = self._current_source_key()
        transition_key = f"{self._route or 'none'}:{key or ''}"
        if transition_key == self._viewer_target_key:
            return False
        self._viewer_target_key = transition_key
        self._reset_stream_stats()
        latest = self._latest_frames.get(key) if key else None
        if latest is not None:
            meta, data = latest
            meta = dict(meta)
            self._last_frame_meta = dict(meta)
            if self._route == ROUTE_ISOLATED:
                self._apply_window_list(meta.get("windows"), meta.get("active_hwnd"))
            if self._decoder is not None:
                self._decoder.submit(meta, bytes(data))
            else:
                self.video.set_frame(meta, bytes(data))
        else:
            self.video.clear_frame(self._placeholder_for_route())
        self._send_viewer_target()
        return True

    # ------------------------------------------------------------------ state / frames
    def _on_state(self, status: dict[str, Any]) -> None:
        if not isinstance(status, dict) or self._quitting:
            return
        self._status = dict(status)
        self._connected = True
        control = status.get("control") or {}
        self._owner = str(control.get("owner") or status.get("control_owner") or "user")
        pending = control.get("pending_request")
        self._pending = pending if isinstance(pending, dict) else None
        if self._pending is not None and self._pending.get("remaining_seconds") is not None:
            self._pending_deadline = time.monotonic() + max(0.0, float(self._pending["remaining_seconds"]))
        else:
            self._pending_deadline = None
        shared = status.get("shared") or {}
        shared_pending = shared.get("pending_request") if isinstance(shared, dict) else None
        self._shared_pending = shared_pending if isinstance(shared_pending, dict) else None
        if self._shared_pending is not None and self._shared_pending.get("remaining_seconds") is not None:
            self._shared_pending_deadline = time.monotonic() + max(0.0, float(self._shared_pending["remaining_seconds"]))
        else:
            self._shared_pending_deadline = None
        shared_approval = shared.get("approval") if isinstance(shared, dict) else None
        self._shared_approval = shared_approval if isinstance(shared_approval, dict) else None
        prompt_id = self._shared_pending.get("id") if self._shared_pending is not None else None
        if prompt_id is not None and prompt_id != self._last_share_prompt_id:
            self._last_share_prompt_id = prompt_id
            self._share_error = ""
            # A new share request must surface the monitor window: restore it from the
            # tray/minimized state (or simply focus it if already open).
            self.show_monitor()
            title = str(self._shared_pending.get("title") or self._shared_pending.get("exe") or "窗口")
            self.video.show_message(f"AI 申请共享窗口：{title}", 3600)
        shared_sessions_raw = shared.get("sessions") if isinstance(shared, dict) else None
        shared_sessions = [s for s in shared_sessions_raw if isinstance(s, dict)] if isinstance(shared_sessions_raw, list) else []

        vdd = status.get("virtual_desktop") or {}
        vdd = vdd if isinstance(vdd, dict) else {}
        vdd_pending = vdd.get("pending_request")
        self._vdd_pending = vdd_pending if isinstance(vdd_pending, dict) else None
        if self._vdd_pending is not None and self._vdd_pending.get("remaining_seconds") is not None:
            self._vdd_pending_deadline = time.monotonic() + max(0.0, float(self._vdd_pending["remaining_seconds"]))
        else:
            self._vdd_pending_deadline = None
        vdd_approval = vdd.get("approval")
        self._vdd_approval = vdd_approval if isinstance(vdd_approval, dict) else None
        vdd_prompt_id = (
            (self._vdd_pending.get("kind"), self._vdd_pending.get("id"))
            if self._vdd_pending is not None
            else None
        )
        if vdd_prompt_id is not None and vdd_prompt_id != self._last_vdd_prompt_id:
            self._last_vdd_prompt_id = vdd_prompt_id
            self._vdd_error = ""
            self.show_monitor()
            if str(self._vdd_pending.get("kind") or "virtual_desktop") == "attach_window":
                title = str(self._vdd_pending.get("title") or self._vdd_pending.get("exe") or "窗口")
                self.video.show_message(f"AI 申请把窗口迁入虚拟桌面VDD：{title}", 3600)
            else:
                try:
                    wc = int(self._vdd_pending.get("window_count") or 0)
                except (TypeError, ValueError):
                    wc = 0
                self.video.show_message("AI 申请使用虚拟桌面VDD（整屏共享）" + (f" · {wc} 个窗口" if wc > 1 else ""), 3600)
        vdd_sessions_raw = vdd.get("sessions")
        vdd_sessions = [s for s in vdd_sessions_raw if isinstance(s, dict)] if isinstance(vdd_sessions_raw, list) else []
        # Route 2 sessions come from status.shared; any legacy full-display entries that
        # still report route="shared-vdd" belong to Route 3 (VDD) in the monitor UI.
        self._route2_sessions = [s for s in shared_sessions if not self._is_vdd_session_dict(s)]
        self._shared_sessions = list(self._route2_sessions)
        for legacy_vdd in shared_sessions:
            if self._is_vdd_session_dict(legacy_vdd):
                vdd_sessions.append(legacy_vdd)
        deduped_vdd: list[dict[str, Any]] = []
        seen_vdd: set[str] = set()
        for session in vdd_sessions:
            sid = self._session_share_id(session)
            if sid and sid in seen_vdd:
                continue
            if sid:
                seen_vdd.add(sid)
            deduped_vdd.append(session)
        self._vdd_sessions = deduped_vdd
        self._update_shared_selection()
        self._update_vdd_selection()
        self._resolve_route_state()
        self._resolve_approval_states()
        settings = status.get("settings") or {}
        preview = status.get("preview") or {}
        resolution = str(preview.get("resolution") or settings.get("preview_resolution") or "1080p")
        if resolution in {"1080p", "720p", "480p"}:
            self._resolution = resolution
        fps_target = preview.get("fps_target")
        if fps_target is None:
            fps_target = settings.get("preview_fps")
        if fps_target is not None:
            try:
                self._fps_cap = float(fps_target)
            except (TypeError, ValueError):
                pass
        # Prune cached frames of sessions that ended, then switch preview only if the
        # current route/target actually changed (manual route choices are preserved;
        # fallback happens only when the selected route stopped being available).
        active_keys = {self._source_to_key(self._session_share_id(s)) for s in (self._route2_sessions + self._vdd_sessions) if self._session_share_id(s)}
        for key in list(self._latest_frames):
            if key.startswith("shared:") and key not in active_keys:
                self._latest_frames.pop(key, None)
        self._apply_route_transition()
        self._update_controls()
        self._refresh_status_text()
        self._update_fps_label()
        state = str(status.get("state") or "")
        # A stopped/failed hidden desktop does not end the monitor while Route 2/3 work
        # (a pending VDD request, an active share/VDD session or an in-flight approval)
        # still needs this window. Auto-quit only when no shared work remains.
        if state in {"stopped", "failed"} and not self._has_shared_work():
            QTimer.singleShot(250, self._finish_quit)

    def _resolve_approval_states(self) -> None:
        """Advance local click loading/error state from server approval records."""
        for manager, approval, attr, error_attr in (
            ("shared", self._shared_approval, "_share_action_pending", "_share_error"),
            ("vdd", self._vdd_approval, "_vdd_action_pending", "_vdd_error"),
        ):
            if not isinstance(approval, dict):
                continue
            state = str(approval.get("state") or "")
            approval_id = str(approval.get("approval_id") or "")
            action = getattr(self, attr)
            try:
                same_request = action is not None and (
                    (action.get("approval_id") and action.get("approval_id") == approval_id)
                    or int(action.get("request_id", -1)) == int(approval.get("request_id", -2))
                )
            except Exception:
                same_request = False
            if state == "approving":
                if same_request and action is not None:
                    action["acknowledged"] = True
                continue
            if state == "approved":
                if same_request:
                    setattr(self, attr, None)
                setattr(self, error_attr, "")
                continue
            if state == "failed":
                if same_request:
                    setattr(self, attr, None)
                if action is not None and str(action.get("action") or "") in {"deny_share", "deny_vdd"}:
                    setattr(self, error_attr, "")
                    continue
                key = f"{manager}:{approval_id}"
                if key in self._seen_approvals:
                    continue
                self._seen_approvals.add(key)
                err = str(approval.get("error") or "共享失败")
                setattr(self, error_attr, err)
                self.video.show_message(f"共享失败：{err}", 8000)
                if not self.isVisible():
                    self.show_monitor()

    # ------------------------------------------------------------------ frame sources
    def _reset_stream_stats(self) -> None:
        self._frame_times.clear()
        self._picture_times.clear()
        self._decoded_times.clear()
        self._painted_times.clear()
        self._received_total = 0
        self._decoded_total = 0
        self._painted_total = 0
        self._last_fresh_seq = None
        self._last_decoded_seq = None
        self._last_displayed_frame_seq = None
        self._last_fresh_at = 0.0
        self._last_frame_meta = {}
        self._degraded_hwnds = set()
        self.video.set_degraded({}, set())

    def _on_video_painted(self, _seq: int = 0) -> None:
        self._painted_total += 1
        self._painted_times.append(time.monotonic())

    def stream_metrics(self) -> dict[str, Any]:
        """Observable stream counters for acceptance checks and troubleshooting."""
        self._update_fps_label()
        now = time.monotonic()
        while self._decoded_times and now - self._decoded_times[0] > 1.0:
            self._decoded_times.popleft()
        while self._painted_times and now - self._painted_times[0] > 1.0:
            self._painted_times.popleft()
        decoder_stats = self._decoder.stats() if self._decoder is not None else {"decoded": 0, "dropped": 0}
        return {
            "received_fps": float(len(self._frame_times)),
            "new_picture_fps": float(len(self._picture_times)),
            "decoded_fps": float(len(self._decoded_times)),
            "painted_fps": float(len(self._painted_times)),
            "received_total": int(self._received_total),
            "decoded_total": int(self._decoded_total),
            "painted_total": int(self._painted_total),
            "decoder": dict(decoder_stats),
            "route": self._route,
            "fps_label": self.fps_label.text(),
        }

    def _on_source_activated(self, index: int) -> None:
        if index < 0:
            return
        route = self.source_combo.itemData(index)
        if not isinstance(route, str) or route not in self._available_routes:
            return
        if not self._available_routes.get(route):
            # Disabled item (non-active route): restore current selection, never switch.
            self._sync_route_combo_state()
            return
        if route == self._route:
            self._sync_route_combo_state()
            return
        self._route = route
        self._apply_route_transition()
        self._sync_window_combo()
        self._update_controls()
        self._refresh_status_text()
        self._update_fps_label()

    def _send_viewer_target(self) -> None:
        active = bool(self._viewer_active)
        if self._route == ROUTE_ISOLATED:
            self.client.set_viewer_target(active, ROUTE_ISOLATED, None)
        elif self._route == ROUTE_SHARED:
            self.client.set_viewer_target(active, ROUTE_SHARED, self._shared_window_id)
        elif self._route == ROUTE_VDD:
            self.client.set_viewer_target(active, ROUTE_VDD, self._vdd_session_id)
        else:
            self.client.set_viewer_target(False, ROUTE_ISOLATED, None)

    def _apply_window_list(self, windows: Any, active_hwnd: Any = None) -> bool:
        if not isinstance(windows, list):
            return False
        entries: list[tuple[int, str, bool]] = []
        for item in windows:
            if not isinstance(item, dict):
                continue
            try:
                hwnd = int(item.get("hwnd") or 0)
            except Exception:
                hwnd = 0
            if not hwnd:
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                title = str(item.get("process_name") or "").split("\\")[-1] or f"窗口 {hwnd}"
            entries.append((hwnd, title, bool(item.get("minimized"))))
        try:
            new_active = int(active_hwnd or 0)
        except Exception:
            new_active = 0
        active_changed = bool(new_active) and new_active != self._isolated_active_hwnd
        if new_active:
            self._isolated_active_hwnd = new_active
        changed = False
        if entries != self._isolated_windows:
            self._isolated_windows = entries
            changed = True
        hwnds = [hwnd for hwnd, _title, _minimized in entries]
        if active_changed and new_active in hwnds:
            # AI switched its active window: follow it even over a prior manual choice.
            if self._selected_window_hwnd != new_active:
                self._selected_window_hwnd = new_active
                changed = True
        if self._selected_window_hwnd not in hwnds:
            fallback = self._isolated_active_hwnd if self._isolated_active_hwnd in hwnds else (hwnds[0] if hwnds else 0)
            if fallback != self._selected_window_hwnd:
                self._selected_window_hwnd = fallback
                changed = True
        if self._route == ROUTE_ISOLATED and (changed or self._window_combo_signature_value() != self._window_signature):
            self._sync_window_combo()
        return changed

    def _on_window_activated(self, index: int) -> None:
        if index < 0:
            return
        if self._route == ROUTE_SHARED:
            sid = str(self.window_combo.itemData(index) or "")
            if not sid or not any(self._session_share_id(s) == sid for s in self._route2_sessions):
                self._sync_window_combo_selection_index()
                return
            if sid != self._shared_window_id:
                self._shared_window_id = sid
                self._apply_route_transition()
                self._update_controls()
                self._refresh_status_text()
                self._update_fps_label()
            return
        if self._route != ROUTE_ISOLATED:
            return
        hwnd = self.window_combo.itemData(index)
        try:
            hwnd_int = int(hwnd or 0)
        except Exception:
            hwnd_int = 0
        if not hwnd_int:
            return
        if self._owner != "user":
            self.video.show_message("请先接管控制，再切换窗口")
            self._sync_window_combo_selection_index()
            return
        self._selected_window_hwnd = hwnd_int
        self._sync_window_combo_selection_index()
        self._on_input_message({"type": "input", "action": "window", "op": "activate", "hwnd": hwnd_int})
        self.video.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_frame(self, meta: dict[str, Any], data: bytes) -> None:
        if self._quitting:
            return
        meta = dict(meta or {})
        if isinstance(meta.get("meta"), dict):
            meta = dict(meta["meta"])
        if str(meta.get("source") or "desktop") == "shared":
            sid = str(meta.get("share_id") or meta.get("session_id") or "")
            if not sid:
                return
            meta["source"] = "shared"
            meta["share_id"] = sid
            source_key = f"shared:{sid}"
        else:
            meta["source"] = "desktop"
            source_key = "desktop"
        self._latest_frames[source_key] = (meta, bytes(data))
        if source_key != self._current_source_key():
            return
        self._last_frame_meta = meta
        is_isolated = source_key == "desktop" and self._route == ROUTE_ISOLATED
        if is_isolated:
            if self._apply_window_list(meta.get("windows"), meta.get("active_hwnd")):
                self._update_controls()
            self._degraded_hwnds = {
                int(item.get("hwnd") or 0) for item in (meta.get("degraded_windows") or []) if item.get("hwnd")
            }
            self.video.set_degraded(meta, self._degraded_hwnds)
        else:
            self._degraded_hwnds = set()
            self.video.set_degraded(meta, set())
        seq = meta.get("seq")
        stale = bool(meta.get("stale"))
        unchanged = bool(meta.get("unchanged"))
        fresh = (not stale) and (seq is None or seq != self._last_fresh_seq)
        if fresh:
            if seq is not None:
                self._last_fresh_seq = seq
            now_mono = time.monotonic()
            self._frame_times.append(now_mono)
            self._received_total += 1
            self._last_fresh_at = now_mono
            if not unchanged:
                self._picture_times.append(now_mono)
        self._update_fps_label()
        self._update_source_tooltip()
        # WGC keepalive frames marked unchanged with the same capture frame_seq carry
        # no new picture: keep the received counter but skip redundant decode/repaint.
        frame_seq = meta.get("frame_seq")
        unchanged_keepalive = (
            unchanged
            and frame_seq is not None
            and self._last_displayed_frame_seq is not None
            and frame_seq == self._last_displayed_frame_seq
        )
        # A repeated stale frame carries no new picture: skip decode and repaint entirely.
        if not unchanged_keepalive and not (stale and seq is not None and seq == self._last_decoded_seq):
            self._last_decoded_seq = seq
            if self._decoder is not None:
                dpr = float(self.video.devicePixelRatioF() or 1.0)
                self._decoder.set_target_size(
                    max(1, int(round(self.video.width() * dpr))),
                    max(1, int(round(self.video.height() * dpr))),
                    dpr,
                )
                self._decoder.submit(self._last_frame_meta, data)
            else:
                self.video.set_frame(self._last_frame_meta, data)
        if self.debug and self.diag_btn is not None and self.diag_btn.isChecked():
            timings = self._last_frame_meta.get("timings_ms") or {}
            pointer = self._last_frame_meta.get("pointer") or {}
            metrics = self.stream_metrics()
            self.video.set_diag_text(
                f"seq={self._last_frame_meta.get('seq')} fps={float(self._last_frame_meta.get('fps_actual') or 0):.1f} "
                f"painted={metrics['painted_fps']:.1f} "
                f"size={self._last_frame_meta.get('width')}x{self._last_frame_meta.get('height')} "
                f"stale={bool(self._last_frame_meta.get('stale'))} total_ms={timings.get('total')} "
                f"pointer=({pointer.get('x')},{pointer.get('y')})"
            )

    def _on_decoded(self, meta: dict[str, Any], image: Any) -> None:
        if self._quitting:
            return
        if self._source_key_for_meta(meta) != self._current_source_key():
            return
        frame_seq = meta.get("frame_seq")
        if frame_seq is not None:
            self._last_displayed_frame_seq = frame_seq
        self._decoded_total += 1
        self._decoded_times.append(time.monotonic())
        self.video.set_image(meta, image)

    def _on_input_message(self, message: dict[str, Any]) -> None:
        self.client.send_json(message)

    def _on_input_error(self, code: str, message: str) -> None:
        if self._quitting:
            return
        text = str(message or code or "操作失败")
        if len(text) > 90:
            text = text[:87] + "…"
        self.video.show_message(text)

    def _on_connection_changed(self, connected: bool, failures: int) -> None:
        if self._quitting:
            return
        self._connected = bool(connected)
        if connected:
            self._send_viewer_target()
        else:
            if failures >= 8:
                self._finish_quit()
                return
        self._update_controls()
        self._refresh_status_text()

    # ------------------------------------------------------------------ user actions
    def _short_error(self, data: dict[str, Any]) -> str:
        message = str(data.get("error") or data.get("message") or "操作失败")
        if len(message) > 90:
            message = message[:87] + "…"
        return message

    def _on_action_result(self, action: str, ok: bool, data: dict[str, Any]) -> None:
        if self._quitting:
            return
        if not ok:
            short = self._short_error(data)
            if action in {"approve_share", "deny_share", "revoke_share"}:
                self._share_action_pending = None
                self._share_error = f"{action} 失败：{short}"
                self.video.show_message(f"共享操作失败：{short}", 8000)
                if not self.isVisible():
                    self.show_monitor()
                self._update_controls()
                self._refresh_status_text()
                return
            if action in {"approve_vdd", "deny_vdd", "revoke_vdd", "detach_vdd_window"}:
                self._vdd_action_pending = None
                self._vdd_error = f"{action} 失败：{short}"
                self.video.show_message(f"虚拟桌面操作失败：{short}", 8000)
                if not self.isVisible():
                    self.show_monitor()
                self._update_controls()
                self._refresh_status_text()
                return
            self.video.show_message(short)
            if action == "stop":
                self._exit_in_progress = False
                # If Exit was triggered from the tray while the window was hidden, surface
                # the error instead of leaving only an invisible toast behind.
                if not self.isVisible():
                    self.show_monitor()
            return
        if action == "stop":
            self._finish_quit()
            return
        if action == "approve_share":
            result = data.get("result") if isinstance(data.get("result"), dict) else {}
            approval = result.get("approval")
            if isinstance(approval, dict):
                self._shared_approval = approval
            if self._share_action_pending is not None:
                self._share_action_pending["acknowledged"] = True
                if isinstance(approval, dict) and approval.get("state") in {"approved", "failed"}:
                    self._resolve_approval_states()
            self._share_error = ""
        elif action == "deny_share":
            self._share_action_pending = None
        elif action == "approve_vdd":
            result = data.get("result") if isinstance(data.get("result"), dict) else {}
            approval = result.get("approval")
            if isinstance(approval, dict):
                self._vdd_approval = approval
            if self._vdd_action_pending is not None:
                self._vdd_action_pending["acknowledged"] = True
                if isinstance(approval, dict) and approval.get("state") in {"approved", "failed"}:
                    self._resolve_approval_states()
            self._vdd_error = ""
        elif action == "deny_vdd":
            self._vdd_action_pending = None
            self._vdd_error = ""
        elif action in {"revoke_vdd", "detach_vdd_window"}:
            self._vdd_action_pending = None
            self._vdd_error = ""
        if action in {
            "approve_control",
            "deny_control",
            "takeover",
            "set_resolution",
            "set_preview_fps",
            "approve_share",
            "deny_share",
            "revoke_share",
            "approve_vdd",
            "deny_vdd",
            "revoke_vdd",
            "detach_vdd_window",
        }:
            status = data.get("status")
            if isinstance(status, dict):
                self._on_state(status)
            self._refresh_status_text()
            self.video.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_allow(self) -> None:
        if self._pending is None:
            return
        self.client.post_control("approve_control", request_id=self._pending.get("id"), timeout=30.0)

    def _on_deny(self) -> None:
        if self._pending is None:
            return
        self.client.post_control("deny_control", request_id=self._pending.get("id"), timeout=30.0)

    def _on_takeover(self) -> None:
        if self._owner != "ai":
            return
        self.client.post_control("takeover", timeout=30.0)

    def _on_share_allow(self) -> None:
        if self._shared_pending is None or self._share_action_pending is not None:
            return
        # Immediate feedback: disable both buttons, show loading text/status, and record
        # when the click was sent. The server acknowledges immediately ("approving") and
        # finishes in the background; WebSocket state then confirms success/failure.
        self._share_action_pending = {
            "action": "approve_share",
            "request_id": self._shared_pending.get("id"),
            "acknowledged": False,
            "sent_at": time.monotonic(),
        }
        self._share_error = ""
        self._update_controls()
        self._refresh_status_text()
        self.video.show_message("正在共享…", 3000)
        self.client.post_control(
            "approve_share",
            request_id=self._shared_pending.get("id"),
            source="user_click",
            timeout=30.0,
        )

    def _on_share_deny(self) -> None:
        if self._shared_pending is None or self._share_action_pending is not None:
            return
        self._share_action_pending = {
            "action": "deny_share",
            "request_id": self._shared_pending.get("id"),
            "acknowledged": True,
            "sent_at": time.monotonic(),
        }
        self._update_controls()
        self._refresh_status_text()
        self.client.post_control(
            "deny_share",
            request_id=self._shared_pending.get("id"),
            source="user_click",
            timeout=30.0,
        )

    def _on_share_revoke(self) -> None:
        self.client.post_control("revoke_share", source="user_click", timeout=30.0)

    def _on_vdd_allow(self) -> None:
        if self._vdd_pending is None or self._vdd_action_pending is not None:
            return
        self._vdd_action_pending = {
            "action": "approve_vdd",
            "request_id": self._vdd_pending.get("id"),
            "acknowledged": False,
            "sent_at": time.monotonic(),
        }
        self._vdd_error = ""
        self._update_controls()
        self._refresh_status_text()
        self.video.show_message("正在共享…", 3000)
        self.client.post_control(
            "approve_vdd",
            request_id=self._vdd_pending.get("id"),
            source="user_click",
            timeout=30.0,
        )

    def _on_vdd_deny(self) -> None:
        if self._vdd_pending is None or self._vdd_action_pending is not None:
            return
        self._vdd_action_pending = {
            "action": "deny_vdd",
            "request_id": self._vdd_pending.get("id"),
            "acknowledged": True,
            "sent_at": time.monotonic(),
        }
        self._update_controls()
        self._refresh_status_text()
        self.client.post_control(
            "deny_vdd",
            request_id=self._vdd_pending.get("id"),
            source="user_click",
            timeout=30.0,
        )

    def _on_vdd_revoke(self) -> None:
        self.client.post_control("revoke_vdd", source="user_click", timeout=30.0)

    def _vdd_return_candidates(self) -> list[tuple[str, str]]:
        """Migrated windows that can be returned individually (excludes AI-launched windows)."""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for session in self._vdd_sessions:
            for item in session.get("moved_windows") or []:
                if not isinstance(item, dict):
                    continue
                hwnd = int(item.get("hwnd") or 0)
                wid = str(item.get("window_id") or (f"win-{hwnd:x}" if hwnd else "")).strip()
                if not wid or wid in seen:
                    continue
                seen.add(wid)
                title = str(item.get("title") or "").strip()
                label = (title[:22] + "…") if len(title) > 22 else title
                out.append((wid, label or wid))
        return out

    def _sync_vdd_return_controls(self, *, visible: bool, busy: bool) -> None:
        candidates = self._vdd_return_candidates() if visible else []
        signature = tuple(candidates)
        if signature != self._vdd_return_signature:
            self._vdd_return_signature = signature
            current = self.vdd_return_combo.currentData()
            self.vdd_return_combo.blockSignals(True)
            self.vdd_return_combo.clear()
            if candidates:
                for wid, label in candidates:
                    self.vdd_return_combo.addItem(label, wid)
                idx = self.vdd_return_combo.findData(current) if current else -1
                self.vdd_return_combo.setCurrentIndex(idx if idx >= 0 else 0)
            else:
                self.vdd_return_combo.addItem("暂无迁入窗口", "")
            self.vdd_return_combo.blockSignals(False)
        has_candidates = bool(candidates)
        self.vdd_return_combo.setEnabled(bool(visible) and has_candidates and not busy)
        self.vdd_return_btn.setEnabled(bool(visible) and has_candidates and not busy)
        pending = self._vdd_action_pending if isinstance(self._vdd_action_pending, dict) else {}
        self.vdd_return_btn.setText("正在返还…" if pending.get("action") == "detach_vdd_window" else "返还所选窗口")
        if visible:
            self.vdd_return_combo.setToolTip(
                "可返还的已迁入窗口：" + "，".join(label for _wid, label in candidates)
                if candidates
                else "当前没有可单独返还的已迁入窗口（AI 启动的窗口请用关闭或收回虚拟桌面）。"
            )

    def _on_vdd_return_selected(self) -> None:
        if not self._vdd_sessions or self._vdd_action_pending is not None:
            return
        wid = str(self.vdd_return_combo.currentData() or "").strip()
        if not wid:
            return
        self._vdd_action_pending = {
            "action": "detach_vdd_window",
            "window_id": wid,
            "acknowledged": True,
            "sent_at": time.monotonic(),
        }
        self._vdd_error = ""
        self._update_controls()
        self._refresh_status_text()
        self.client.post_control(
            "detach_vdd_window",
            window_ids=[wid],
            source="user_click",
            timeout=30.0,
        )

    def _on_resolution_changed(self, index: int) -> None:
        if self._updating_ui:
            return
        value = self.resolution_combo.itemData(index)
        if value:
            self._request_resolution(str(value))

    def _request_resolution(self, value: str) -> None:
        if value == self._resolution:
            self._update_controls()
            return
        self._resolution = value
        self._update_controls()
        self.client.post_control("set_resolution", resolution=value, timeout=8.0)

    def _on_fps_changed(self, index: int) -> None:
        if self._updating_ui:
            return
        value = self.fps_combo.itemData(index)
        if value is not None:
            self._request_fps(float(value))

    def _request_fps(self, value: float) -> None:
        if abs(float(value) - float(self._fps_cap)) < 0.01:
            self._update_controls()
            return
        self._fps_cap = float(value)
        self._update_controls()
        self.client.post_control("set_preview_fps", fps=float(value), timeout=8.0)

    @staticmethod
    def _approval_is_approving(approval: Any) -> bool:
        return isinstance(approval, dict) and str(approval.get("state") or "") == "approving"

    def _has_shared_work(self) -> bool:
        """Route 2/3 work that still needs the monitor even if the hidden desktop is stopped."""
        return (
            bool(self._shared_sessions)
            or self._shared_pending is not None
            or self._approval_is_approving(self._shared_approval)
            or bool(self._vdd_sessions)
            or self._vdd_pending is not None
            or self._approval_is_approving(self._vdd_approval)
        )

    def _has_live_work(self) -> bool:
        state = str(self._status.get("state") or "idle")
        return state in {"running", "paused"} or self._has_shared_work()

    def _on_tray_exit(self, *_: Any) -> None:
        """Tray Exit is the single exit entry point: it closes the session and all shares."""
        if self._has_live_work():
            self._on_close_desktop()
        else:
            self._finish_quit()

    def _on_close_desktop(self) -> None:
        if self._exit_in_progress or not self._has_live_work():
            return
        # The window X only hides to the tray, so this confirmation is always triggered from
        # the tray (the window may be hidden). A dialog parented to a hidden window can open
        # behind other apps, so always use a top-level, always-on-top confirmation.
        box = QMessageBox(None)
        box.setWindowTitle("退出监控")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(
            "退出将结束隔离桌面、收回全部共享窗口与虚拟桌面VDD（窗口还原到原位置），并退出监控窗口和托盘。"
        )
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        confirm = box.addButton("退出", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(cancel)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        QTimer.singleShot(0, lambda: self._bring_dialog_to_front(box))
        box.exec()
        if box.clickedButton() is not confirm:
            return
        self._exit_in_progress = True
        self.video.show_message("正在退出并收回共享…", 5000)
        self.client.post_control("stop", timeout=30.0)

    @staticmethod
    def _bring_dialog_to_front(box: QMessageBox) -> None:
        try:
            box.raise_()
            box.activateWindow()
            MonitorWindow._force_hwnd_to_front(int(box.winId()))
        except Exception:
            pass

    # ------------------------------------------------------------------ window / tray
    def _update_viewer_active(self) -> None:
        active = bool(self.isVisible() and not self.isMinimized() and not self._quitting)
        if active != self._viewer_active:
            self._viewer_active = active
            self._send_viewer_target()
        settings = self._status.get("settings") if isinstance(self._status, dict) else None
        if isinstance(settings, dict) and str(settings.get("vdd_lifecycle") or "") == "visible":
            if active != self._monitor_visible_sent:
                self._monitor_visible_sent = active
                try:
                    self.client.post_control("monitor_visibility", visible=active, timeout=8.0)
                except Exception:
                    pass

    @staticmethod
    def _force_hwnd_to_front(hwnd: int) -> None:
        try:
            import ctypes
            import sys

            if sys.platform != "win32" or not hwnd:
                return
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int
            flags = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
            user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, flags)  # HWND_TOPMOST
            user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, flags)  # HWND_NOTOPMOST
        except Exception:
            pass

    def _force_to_front(self) -> None:
        """Bring the window above other apps even when Windows denies foreground activation."""
        self._force_hwnd_to_front(int(self.winId()))

    def show_monitor(self) -> None:
        state = self.windowState()
        minimized = self.isMinimized() or bool(state & Qt.WindowState.WindowMinimized)
        if minimized:
            # Clear the minimized flag explicitly; otherwise tray/taskbar activation on
            # Windows can leave the window stuck in the iconic (invisible) state.
            self.setWindowState(state & ~Qt.WindowState.WindowMinimized)
            if self.isMinimized():
                self.showNormal()
        self.show()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        self._force_to_front()
        self.video.setFocus(Qt.FocusReason.OtherFocusReason)
        self._update_viewer_active()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in {QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick}:
            self.show_monitor()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._info_widths_applied:
            self._info_widths_applied = True
            self._apply_fixed_info_widths()
        self._update_viewer_active()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        super().hideEvent(event)
        self._update_viewer_active()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._update_viewer_active()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._quitting:
            event.accept()
            return
        event.ignore()
        self.hide()
        self._update_viewer_active()
        if not self._hidden_notice_shown:
            self._hidden_notice_shown = True
            try:
                self.tray.showMessage("IsolCUA 隔离桌面监控仍在运行", "窗口已最小化到托盘，双击托盘图标可重新打开。", QSystemTrayIcon.MessageIcon.Information, 3000)
            except Exception:
                pass
