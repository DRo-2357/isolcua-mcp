"""Unit tests for monitor stream metrics, keepalive skip, decoder prescale and DPR."""
from __future__ import annotations

import io
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QSize
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from windows_mcp_isolated.monitor.app import FrameDecoder, MonitorWindow, VideoWidget
from windows_mcp_isolated.monitor.client import PreviewClient


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _jpeg_bytes(width: int, height: int, color: tuple[int, int, int] = (20, 40, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _status() -> dict:
    return {
        "state": "running",
        "control_owner": "user",
        "control": {"owner": "user", "state": "user", "pending_request": None, "last_end_reason": None},
        "settings": {"preview_resolution": "1080p"},
        "preview": {"resolution": "1080p", "fps_actual": 10.0, "fps_target": 30.0},
    }


def _pump_until(predicate, timeout: float = 2.0) -> None:
    app = _app()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    assert predicate(), "condition not reached"


def test_stream_metrics_count_received_decoded_painted_and_skip_keepalive() -> None:
    app = _app()
    window = MonitorWindow(PreviewClient(1, "test-token"), debug=False)
    try:
        window.show()
        app.processEvents()
        window._on_state(_status())
        jpeg = _jpeg_bytes(160, 120)
        painted_events: list[int] = []
        window.video.frame_painted.connect(lambda seq: painted_events.append(seq))
        meta = {
            "seq": 1,
            "frame_seq": 1,
            "width": 160,
            "height": 120,
            "capture_width": 160,
            "capture_height": 120,
            "stale": False,
            "unchanged": False,
        }
        window._on_frame(meta, jpeg)
        _pump_until(lambda: window.video._pixmap is not None and not window.video._pixmap.isNull())
        _pump_until(lambda: window.stream_metrics()["painted_total"] >= 1)
        metrics = window.stream_metrics()
        assert metrics["received_total"] == 1
        assert metrics["decoded_total"] == 1
        assert metrics["painted_total"] >= 1
        assert metrics["painted_fps"] >= 0.0
        assert metrics["received_fps"] == 1.0 and metrics["new_picture_fps"] == 1.0
        assert metrics["decoder"]["decoded"] >= 1
        assert painted_events and painted_events[-1] == 1
        painted_after_first = window.stream_metrics()["painted_total"]

        # WGC keepalive: unchanged=true with the same capture frame_seq counts as received
        # but must not be decoded or repainted.
        window._on_frame(dict(meta, seq=2, unchanged=True), jpeg)
        _pump_until(lambda: window.stream_metrics()["received_total"] == 2)
        time.sleep(0.1)
        app.processEvents()
        metrics2 = window.stream_metrics()
        assert metrics2["received_total"] == 2
        assert metrics2["decoded_total"] == 1
        assert metrics2["painted_total"] == painted_after_first
        assert len(window._picture_times) == 1

        # A new capture frame_seq is decoded and painted again.
        window._on_frame(dict(meta, seq=3, frame_seq=2, unchanged=False), _jpeg_bytes(160, 120, (200, 30, 30)))
        _pump_until(lambda: window.stream_metrics()["decoded_total"] == 2 and window.stream_metrics()["painted_total"] > painted_after_first)
        metrics3 = window.stream_metrics()
        assert metrics3["received_total"] == 3
        assert len(window._picture_times) == 2
        assert metrics3["decoder"]["decoded"] >= 2
    finally:
        window._finish_quit()


def test_frame_decoder_prescale_and_dpr_logical_frame_size() -> None:
    app = _app()
    decoder = FrameDecoder(workers=1)
    results: list[tuple[dict, QImage]] = []
    decoder.decoded.connect(lambda meta, image: results.append((meta, image)))
    try:
        decoder.set_target_size(100, 100, 1.0)
        decoder.submit({"seq": 1, "frame_seq": 1, "share_id": "s1"}, _jpeg_bytes(200, 100))
        _pump_until(lambda: bool(results))
        meta, image = results[0]
        assert meta["seq"] == 1
        assert image.width() == 100 and image.height() == 50
        assert decoder.stats()["decoded"] == 1
    finally:
        decoder.stop()

    # High-DPI frames carry DPR while VideoWidget keeps logical size for pointer/aspect mapping.
    widget = VideoWidget()
    widget.resize(800, 400)
    image = QImage(200, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("#204060"))
    image.setDevicePixelRatio(2.0)
    widget.set_image({"width": 200, "height": 100, "capture_width": 200, "capture_height": 100}, image)
    assert widget._frame_size == QSize(100, 50)
    rect = widget.content_rect()
    assert round(rect.width()) == 800 and round(rect.height()) == 400
    widget.deleteLater()
    app.processEvents()
