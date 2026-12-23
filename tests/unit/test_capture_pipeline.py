"""Unit tests for the single-source render pipeline.

Every pixel of a frame comes from one source: the window's own PrintWindow bitmap.
These tests pin the invariants that replaced the old overlay + relative-guard design:

* a failed capture never replaces the last valid bitmap and is reported as degraded;
* content is never judged (no acceptance heuristic, no "accept after N strikes");
* the frame signature is content based, so an identical picture is reused and a
  changed one is not;
* the overlay parameters are gone from the API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import io

import numpy as np
import pytest
from PIL import Image

from windows_mcp_isolated.runtime.capture import RenderPipeline


@dataclass
class FakeRecord:
    hwnd: int
    rect: dict[str, int]
    title: str = "window"
    class_name: str = "TestWnd"
    minimized: bool = False
    z_index: int = 0
    window_id: int = 1
    pid: int = 4242
    process_name: str = "fake.exe"

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "hwnd": self.hwnd,
            "title": self.title,
            "class_name": self.class_name,
            "pid": self.pid,
            "process_name": self.process_name,
            "rect": dict(self.rect),
            "minimized": self.minimized,
            "z_index": self.z_index,
        }


class FakeRegistry:
    def __init__(self, records: list[FakeRecord]) -> None:
        self._records = records

    def list_windows(self) -> list[FakeRecord]:
        return list(self._records)


@dataclass
class FakeOutcome:
    ok: bool
    reason: str = ""
    view: Any = None
    width: int = 0
    height: int = 0
    took_ms: float = 1.0
    on_section: bool = True
    rect: dict[str, int] | None = None


class FakeCapturer:
    """Returns a fixed BGRA bitmap per window, or a failure reason when configured."""

    def __init__(self, images: dict[int, np.ndarray]) -> None:
        self.images = images
        self.failures: dict[int, str] = {}
        self.calls: list[int] = []

    def capture(self, hwnd: int, width: int, height: int, *, timeout: float = 0.25) -> FakeOutcome:
        self.calls.append(int(hwnd))
        reason = self.failures.get(int(hwnd))
        if reason:
            return FakeOutcome(False, reason)
        view = self.images[int(hwnd)]
        if view.shape[0] != height or view.shape[1] != width:
            return FakeOutcome(False, "geometry_changed")
        return FakeOutcome(True, "", view=view, width=width, height=height)

    def stats(self) -> dict[str, Any]:
        return {"mode": "fake"}


class FakeDiag:
    def __init__(self) -> None:
        self.counters: dict[str, int] = {}

    def inc(self, name: str, value: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + value

    def observe(self, name: str, ms: float) -> None:  # noqa: ARG002
        pass

    def set(self, name: str, value: Any) -> None:  # noqa: ARG002
        pass


def _bgra(width: int, height: int, *, left=(0, 0, 255), right=(255, 0, 0)) -> np.ndarray:
    """Two-colour BGRA bitmap: blue-ish left half, red-ish right half."""
    view = np.zeros((height, width, 4), dtype=np.uint8)
    view[:, : width // 2, 0] = left[2]
    view[:, : width // 2, 1] = left[1]
    view[:, : width // 2, 2] = left[0]
    view[:, width // 2 :, 0] = right[2]
    view[:, width // 2 :, 1] = right[1]
    view[:, width // 2 :, 2] = right[0]
    view[:, :, 3] = 255
    return view


def _record(hwnd: int = 1001, *, left: int = 0, top: int = 0, width: int = 400, height: int = 300, **kwargs: Any) -> FakeRecord:
    return FakeRecord(hwnd=hwnd, rect={"left": left, "top": top, "right": left + width, "bottom": top + height}, **kwargs)


def _render(pipeline: RenderPipeline, **kwargs: Any):
    params: dict[str, Any] = {
        "scale": 1.0,
        "max_image_size": (0, 0),
        "output_format": "png",
        "budget_ms": 5_000.0,
        "capture_timeout": 1.0,
        "include_displays": False,
    }
    params.update(kwargs)
    return pipeline.render(**params)


def _pixels(result) -> np.ndarray:
    return np.asarray(Image.open(io.BytesIO(result.png)).convert("RGB"), dtype=np.uint8)


def test_failed_capture_keeps_last_valid_bitmap_and_reports_degradation() -> None:
    record = _record()
    capturer = FakeCapturer({record.hwnd: _bgra(400, 300)})
    pipeline = RenderPipeline(FakeRegistry([record]), capturer, diag=FakeDiag())

    first = _render(pipeline)
    assert first.failed_windows == []
    assert first.degraded_windows == []
    assert capturer.calls == [record.hwnd]

    capturer.failures[record.hwnd] = "printwindow_failed"
    second = _render(pipeline, force_refresh=True)

    # The picture is unchanged: the failed capture did not replace the valid bitmap.
    assert np.array_equal(_pixels(first), _pixels(second))
    reasons = [item["reason"] for item in second.degraded_windows]
    assert reasons == ["capture_failed:printwindow_failed"]
    assert second.failed_windows and second.failed_windows[0]["hwnd"] == record.hwnd
    assert second.capture_stats["degraded"] == 1


def test_geometry_change_is_reported_as_degraded_without_losing_the_bitmap() -> None:
    record = _record()
    capturer = FakeCapturer({record.hwnd: _bgra(400, 300)})
    pipeline = RenderPipeline(FakeRegistry([record]), capturer, diag=FakeDiag())
    first = _render(pipeline)

    capturer.failures[record.hwnd] = "geometry_changed"
    second = _render(pipeline, force_refresh=True)

    assert np.array_equal(_pixels(first), _pixels(second))
    assert [item["reason"] for item in second.degraded_windows] == ["geometry_changed"]
    assert second.failed_windows == []


def test_content_is_never_judged_and_uniform_chromium_is_only_counted() -> None:
    record = _record(class_name="Chrome_WidgetWin_1", title="browser")
    flat = np.full((300, 400, 4), 255, dtype=np.uint8)
    diag = FakeDiag()
    capturer = FakeCapturer({record.hwnd: _bgra(400, 300)})
    pipeline = RenderPipeline(FakeRegistry([record]), capturer, diag=diag)

    first = _render(pipeline)
    assert first.capture_stats["captured"] == 1
    # The first paint of a window may legitimately be flat, so it is not suspicious.
    assert diag.counters.get("capture_uniform_chromium") is None

    capturer.images[record.hwnd] = flat
    second = _render(pipeline, force_refresh=True)

    # A successful capture is cached as-is (no acceptance heuristic) ...
    assert second.capture_stats["captured"] == 1
    assert second.degraded_windows == []
    assert np.array_equal(_pixels(second)[0:300, 0:400], np.full((300, 400, 3), 255, dtype=np.uint8))
    # ... and a sudden collapse to one flat colour at unchanged geometry is only counted.
    assert diag.counters.get("capture_uniform_chromium") == 1


def test_flat_capture_after_a_geometry_change_is_retried_once() -> None:
    record = _record(class_name="Chrome_WidgetWin_1", title="browser")
    capturer = FakeCapturer({record.hwnd: _bgra(400, 300)})
    diag = FakeDiag()
    pipeline = RenderPipeline(FakeRegistry([record]), capturer, diag=diag)
    _render(pipeline)

    # The window grows and the fresh capture is flat (Chromium has not repainted yet):
    # exactly one retry, and whatever it returns is used.
    record.rect = {"left": 0, "top": 0, "right": 600, "bottom": 450}
    capturer.images[record.hwnd] = np.full((450, 600, 4), 255, dtype=np.uint8)
    result = _render(pipeline)

    assert capturer.calls[-2:] == [record.hwnd, record.hwnd]
    assert diag.counters.get("capture_uniform_retry") == 1
    assert diag.counters.get("capture_uniform_chromium") is None
    assert result.capture_stats["captured"] == 1
    assert result.degraded_windows == []


def test_identical_content_reuses_the_previous_frame_and_changes_do_not() -> None:
    record = _record()
    capturer = FakeCapturer({record.hwnd: _bgra(400, 300)})
    pipeline = RenderPipeline(FakeRegistry([record]), capturer, diag=FakeDiag())

    first = _render(pipeline, output_format="jpeg")
    assert first.unchanged is False
    second = _render(pipeline, output_format="jpeg")
    assert second.unchanged is True
    assert second.png == first.png

    capturer.images[record.hwnd] = _bgra(400, 300, left=(0, 255, 0), right=(0, 0, 255))
    third = _render(pipeline, output_format="jpeg", force_refresh=True)
    assert third.unchanged is False
    assert third.png != first.png


def test_overlay_parameters_are_gone() -> None:
    record = _record()
    pipeline = RenderPipeline(FakeRegistry([record]), FakeCapturer({record.hwnd: _bgra(400, 300)}), diag=FakeDiag())
    with pytest.raises(TypeError):
        pipeline.render(window_overlays={record.hwnd: {"data": b"", "rect": {}}})  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        pipeline.render(overlay_max_age=5.0)  # type: ignore[call-arg]
