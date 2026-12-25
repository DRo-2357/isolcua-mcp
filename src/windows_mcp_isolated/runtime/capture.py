"""Hidden-desktop frame composition (render pipeline).

The pipeline turns a window snapshot into one composited frame:

1. **snapshot** — cheap per-frame enumeration with change detection (geometry,
   z-order, title, visibility) and a cached pid -> image-path table;
2. **schedule** — decide which windows must be re-rendered this frame
   (new / moved / resized / retitled / touched by input / too old), skip windows
   that are fully covered by opaque windows above them, and stop once the
   per-frame time budget is spent;
3. **capture** — every ``PrintWindow`` goes through the capture service, which
   runs it in a killable helper process (see
   :mod:`windows_mcp_isolated.runtime.capture_service`);
4. **compose** — paste cached, already-scaled window bitmaps bottom-to-top into a
   numpy canvas;
5. **encode** — skip everything when nothing changed, otherwise JPEG (Pillow) or
   PNG.

Every pixel comes from exactly one source: the window's own ``PrintWindow``
bitmap. There is no second source (no CDP page overlay) and no acceptance
heuristic: a capture that fails is never cached, the last valid bitmap is kept,
and the window is reported in ``degraded_windows``.

Frames are composed directly at the output resolution: each window is resized
once to its final on-screen size instead of building a full virtual-screen frame
and downscaling it afterwards.
"""

from __future__ import annotations

import dataclasses
import io
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from PIL import Image

try:  # Fast decode/resize path; Pillow remains the fallback.
    import cv2 as _cv2
except Exception:  # pragma: no cover - optional acceleration
    _cv2 = None

from windows_mcp_isolated.errors import CAPTURE_UNAVAILABLE, WMISError
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.runtime.windows import WindowRecord, WindowRegistry

# Menus, tooltips and drop shadows appear and disappear constantly and are the
# most likely windows to fail or hang in PrintWindow: they get a low priority and
# never turn a frame into a hard error.
TRANSIENT_CLASSES = {"#32768", "tooltips_class32", "ComboLBox", "tooltips_class32"}
# Pure decoration: never rendered.
SKIP_CLASSES = {"SysShadow"}
# How many distinct output geometries keep their own scaled-bitmap cache.
MAX_OUTPUT_STATES = 4
# Upper bound on "must capture" windows (no cached layer) per frame, so a cold start
# can never turn into an unbounded capture burst.
MAX_MUST_CAPTURES = 6
# Tripwire only (no behaviour change): a Chromium top-level window whose whole
# bitmap is one flat colour is counted so an un-composited surface can never
# appear silently in production.
UNIFORM_SAMPLE_STEP = 16
UNIFORM_STD_MAX = 1.0
# A window that is not the topmost one is refreshed at least this often even when the
# per-frame capture budget is exhausted by the top window (anti-starvation floor).
BACKGROUND_FLOOR_S = 1.0
# A Chromium window that answers PrintWindow with a flat surface right after creation or
# a geometry change gets one short retry (it usually has not repainted yet).
UNIFORM_RETRY_DELAY_S = 0.05


@dataclass
class CaptureResult:
    png: bytes
    width: int
    height: int
    origin_x: int
    origin_y: int
    scale: float
    capture_width: int
    capture_height: int
    windows: list[dict[str, Any]]
    failed_windows: list[dict[str, Any]]
    displays: list[dict[str, Any]]
    format: str = "png"
    fullscreen: bool = True
    timings_ms: dict[str, float] = field(default_factory=dict)
    pointer: dict[str, Any] | None = None
    degraded_windows: list[dict[str, Any]] = field(default_factory=list)
    capture_stats: dict[str, Any] = field(default_factory=dict)
    unchanged: bool = False
    skipped: str = ""
    active_hwnd: int = 0

    def meta(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "scale": self.scale,
            "capture_width": self.capture_width,
            "capture_height": self.capture_height,
            "windows": self.windows,
            "failed_windows": self.failed_windows,
            "displays": self.displays,
            "format": self.format,
            "fullscreen": self.fullscreen,
            "timings_ms": self.timings_ms,
            "pointer": self.pointer,
            "degraded_windows": self.degraded_windows,
            "capture_stats": self.capture_stats,
            "unchanged": self.unchanged,
            "skipped": self.skipped,
            "active_hwnd": int(self.active_hwnd or 0),
        }

    def to_dict(self, *, include_png: bool = False) -> dict[str, Any]:
        data = self.meta()
        data["png_base64"] = None
        if include_png:
            import base64

            data["png_base64"] = base64.b64encode(self.png).decode("ascii")
        return data


def get_displays() -> list[dict[str, Any]]:
    x, y, width, height = api.get_virtual_screen_metrics()
    if width <= 0 or height <= 0:
        width = int(api.user32.GetSystemMetrics(0)) or 0
        height = int(api.user32.GetSystemMetrics(1)) or 0
        x = y = 0
    dpi = 96
    try:
        dpi = int(api.user32.GetDpiForSystem()) or 96
    except Exception:
        pass
    bounds = {"left": x, "top": y, "right": x + width, "bottom": y + height, "width": width, "height": height}
    return [
        {
            "index": 0,
            "device": r"\\.\DISPLAY1",
            "primary": True,
            "bounds": dict(bounds),
            "work_area": dict(bounds),
            "resolution": f"{width}x{height}",
            "orientation": "landscape" if width >= height else "portrait",
            "effective_dpi": dpi,
            "scale": dpi / 96.0,
        }
    ]


# ---------------------------------------------------------------------------
# Rectangle helpers (occlusion culling)
# ---------------------------------------------------------------------------
def _rects_intersect(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def _subtract_rect(rects: list[tuple[int, int, int, int]], cover: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """Return the parts of ``rects`` not covered by ``cover``."""
    out: list[tuple[int, int, int, int]] = []
    for left, top, right, bottom in rects:
        if not _rects_intersect((left, top, right, bottom), cover):
            out.append((left, top, right, bottom))
            continue
        cl, ct, cr, cb = cover
        if cl > left:
            out.append((left, top, cl, bottom))
        if cr < right:
            out.append((cr, top, right, bottom))
        inner_left = max(left, cl)
        inner_right = min(right, cr)
        if ct > top:
            out.append((inner_left, top, inner_right, ct))
        if cb < bottom:
            out.append((inner_left, cb, inner_right, bottom))
    return [r for r in out if r[2] > r[0] and r[3] > r[1]]


def _is_transient(record: WindowRecord) -> bool:
    if record.class_name in TRANSIENT_CLASSES:
        return True
    if record.class_name.startswith("Chrome_WidgetWin"):
        try:
            return bool(api.get_window_owner(record.hwnd))
        except Exception:
            return False
    return False


def _is_chromium_top_level(record: WindowRecord) -> bool:
    """A real Chromium browser window (not an owned popup such as a menu or bubble)."""
    if not record.class_name.startswith("Chrome_WidgetWin"):
        return False
    try:
        return not api.get_window_owner(record.hwnd)
    except Exception:
        return False


def _is_opaque(record: WindowRecord) -> bool:
    """Best-effort: treat a window as an occluder unless it is known to be see-through."""
    try:
        ex_style = api.get_window_style(record.hwnd)
    except Exception:
        return True
    # WS_EX_LAYERED (0x80000) / WS_EX_TRANSPARENT (0x20)
    return not (ex_style & 0x00080000 or ex_style & 0x00000020)


# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------
def _resize_rgb(image: np.ndarray, width: int, height: int) -> np.ndarray:
    if image.shape[1] == width and image.shape[0] == height:
        return image
    if _cv2 is not None:
        interpolation = _cv2.INTER_AREA if (width <= image.shape[1] and height <= image.shape[0]) else _cv2.INTER_LINEAR
        return _cv2.resize(image, (width, height), interpolation=interpolation)
    pil = Image.fromarray(image, "RGB")
    resample = Image.Resampling.BOX if (width <= image.shape[1] and height <= image.shape[0]) else Image.Resampling.BILINEAR
    return np.asarray(pil.resize((width, height), resample), dtype=np.uint8)


def _bgra_to_rgb(view: np.ndarray, width: int, height: int) -> np.ndarray:
    """Scale a BGRA capture view to ``(height, width, 3)`` RGB in one pass."""
    if _cv2 is not None:
        if view.shape[1] != width or view.shape[0] != height:
            interpolation = _cv2.INTER_AREA if (width <= view.shape[1] and height <= view.shape[0]) else _cv2.INTER_LINEAR
            scaled = _cv2.resize(view, (width, height), interpolation=interpolation)
        else:
            scaled = view
        return _cv2.cvtColor(scaled, _cv2.COLOR_BGRA2RGB)
    pil = Image.frombuffer("RGBA", (view.shape[1], view.shape[0]), view.tobytes(), "raw", "BGRA", 0, 1)
    if pil.mode != "RGB":
        pil = pil.convert("RGB")
    if pil.size != (width, height):
        resample = Image.Resampling.BOX if (width <= pil.width and height <= pil.height) else Image.Resampling.BILINEAR
        pil = pil.resize((width, height), resample)
    return np.asarray(pil, dtype=np.uint8)


def _content_digest(payload: Any) -> bytes:
    """Content checksum used by the frame signature.

    The signature decides whether a frame is identical to the previous one and can
    therefore reuse the previous JPEG. It must be based on *content*: an earlier
    version used ``id(bytes)`` for CDP overlays and a 32x18 downsample for window
    bitmaps, so a recycled object address (or a small repaint) made two different
    pictures look "unchanged" and the stream jumped back to an older JPEG —
    visible as a periodic flicker.

    CRC32 + Adler32 over the full buffer costs ~1 ms for a 1728x1080 window
    (blake2b/md5 are ~13 ms) and gives a 64-bit content identity.
    """
    if isinstance(payload, np.ndarray):
        if not payload.flags["C_CONTIGUOUS"]:
            payload = np.ascontiguousarray(payload)
        buffer = payload.data
    else:
        buffer = payload
    crc = zlib.crc32(buffer) & 0xFFFFFFFF
    adler = zlib.adler32(buffer) & 0xFFFFFFFF
    return crc.to_bytes(4, "big") + adler.to_bytes(4, "big")


def _fingerprint(image: np.ndarray) -> bytes:
    return _content_digest(image)


def _looks_uniform(image: np.ndarray) -> bool:
    """True when a whole bitmap is one flat colour (cheap, sampled, per channel)."""
    if image.size == 0:
        return False
    sample = image[::UNIFORM_SAMPLE_STEP, ::UNIFORM_SAMPLE_STEP, :].astype(np.float32)
    if sample.size == 0:
        return False
    # Per channel: a red/blue split image has a constant channel mean but is not flat.
    return float(sample.reshape(-1, sample.shape[-1]).std(axis=0).max()) < UNIFORM_STD_MAX


def _paste(canvas: np.ndarray, image: np.ndarray, x: int, y: int) -> bool:
    """Paste ``image`` at ``(x, y)`` onto ``canvas``, clipping overflow."""
    ch, cw = canvas.shape[:2]
    ih, iw = image.shape[:2]
    src_left = max(0, -x)
    src_top = max(0, -y)
    src_right = min(iw, cw - x)
    src_bottom = min(ih, ch - y)
    if src_right <= src_left or src_bottom <= src_top:
        return False
    canvas[y + src_top : y + src_bottom, x + src_left : x + src_right] = image[src_top:src_bottom, src_left:src_right]
    return True


class LegacyCapturer:
    """In-process ``PrintWindow`` fallback (no hang isolation).

    Only used when ``WMIS_CAPTURE_HELPER=off`` or by the compatibility
    :func:`compose_frame` wrapper.
    """

    def capture(self, hwnd: int, width: int, height: int, *, timeout: float = 0.25) -> Any:
        from windows_mcp_isolated.runtime.capture_service import CaptureOutcome

        if not api.is_window(hwnd):
            return CaptureOutcome(False, "gone")
        before = api.get_window_rect(hwnd).to_dict()
        if before["width"] != int(width) or before["height"] != int(height):
            return CaptureOutcome(False, "geometry_changed", rect=before)
        started = time.monotonic()
        raw = api.capture_window_bitmap(int(hwnd), int(width), int(height))
        if raw is None:
            return CaptureOutcome(False, "printwindow_failed", rect=before)
        after = api.get_window_rect(hwnd).to_dict()
        if after != before or not api.is_window(hwnd):
            return CaptureOutcome(False, "geometry_changed", rect=after)
        view = np.frombuffer(raw, dtype=np.uint8, count=int(width) * int(height) * 4).reshape(int(height), int(width), 4)
        return CaptureOutcome(
            True,
            "",
            view=view,
            width=int(width),
            height=int(height),
            took_ms=(time.monotonic() - started) * 1000,
            on_section=False,
            rect=after,
        )

    def stats(self) -> dict[str, Any]:
        return {"enabled": False, "mode": "in-process"}


@dataclass
class _Layer:
    hwnd: int
    src_size: tuple[int, int]
    dst_size: tuple[int, int]
    image: np.ndarray
    fingerprint: bytes
    captured_at: float


@dataclass
class _OutputState:
    """Per-output-geometry cache.

    The preview stream and the AI tool path render the same windows at different
    output scales. Sharing one scaled-bitmap cache between them made every tool
    capture invalidate the preview layers, and the budget then pasted a rescaled
    tool-scale bitmap (``stale_scaled``) that alternated with fresh preview
    captures — a periodic flicker. Each output geometry therefore keeps its own
    layers and JPEG-reuse state.
    """

    layers: dict[int, _Layer] = field(default_factory=dict)
    last_signature: tuple[Any, ...] | None = None
    last_jpeg: bytes | None = None
    last_result: CaptureResult | None = None
    used_at: float = 0.0


class RenderPipeline:
    """Caching, budgeted compositor shared by the preview stream and the tools."""

    def __init__(
        self,
        registry: WindowRegistry,
        capturer: Any,
        *,
        diag: Any = None,
        adaptive: bool = True,
    ) -> None:
        self.registry = registry
        self.capturer = capturer
        self.diag = diag
        self.adaptive = bool(adaptive)
        self._lock = threading.RLock()
        self._states: dict[tuple[int, int], _OutputState] = {}
        self._last_jpeg_state: _OutputState | None = None
        self._prev: dict[int, tuple[Any, ...]] = {}
        self._input_epoch = -1
        self._overload = 0.0
        self._last_background_at = 0.0

    # ------------------------------------------------------------------
    def _inc(self, name: str, value: int = 1) -> None:
        if self.diag is not None:
            try:
                self.diag.inc(name, value)
            except Exception:
                pass

    def _observe(self, name: str, ms: float) -> None:
        if self.diag is not None:
            try:
                self.diag.observe(name, ms)
            except Exception:
                pass

    def _set(self, name: str, value: Any) -> None:
        if self.diag is not None:
            try:
                self.diag.set(name, value)
            except Exception:
                pass

    def reset(self) -> None:
        with self._lock:
            self._states.clear()
            self._last_jpeg_state = None
            self._prev.clear()

    def _state_for(self, out_width: int, out_height: int) -> _OutputState:
        key = (int(out_width), int(out_height))
        state = self._states.get(key)
        if state is None:
            state = _OutputState()
            self._states[key] = state
            if len(self._states) > MAX_OUTPUT_STATES:
                oldest = min(self._states.items(), key=lambda item: item[1].used_at)[0]
                self._states.pop(oldest, None)
        state.used_at = time.monotonic()
        return state

    # ------------------------------------------------------------------
    def render(
        self,
        *,
        scale: float = 1.0,
        region: list[int] | None = None,
        display: list[int] | None = None,
        max_image_size: tuple[int, int] = (1920, 1080),
        output_format: str = "png",
        jpeg_quality: int = 70,
        budget_ms: float = 45.0,
        capture_timeout: float = 0.25,
        force_refresh: bool = False,
        input_epoch: int = 0,
        top_max_age: float = 0.2,
        background_max_age: float = 0.5,
        occluded_max_age: float = 1.0,
        frame_ms: float | None = None,
        pointer: dict[str, Any] | None = None,
        lock_timeout: float | None = None,
        include_displays: bool = True,
    ) -> CaptureResult:
        if lock_timeout is None:
            acquired = self._lock.acquire()
        else:
            acquired = self._lock.acquire(timeout=max(0.0, float(lock_timeout)))
        if not acquired:
            return self._busy_result(pointer)
        try:
            return self._render_locked(
                scale=scale,
                region=region,
                display=display,
                max_image_size=max_image_size,
                output_format=output_format,
                jpeg_quality=jpeg_quality,
                budget_ms=budget_ms,
                capture_timeout=capture_timeout,
                force_refresh=force_refresh,
                input_epoch=input_epoch,
                top_max_age=top_max_age,
                background_max_age=background_max_age,
                occluded_max_age=occluded_max_age,
                frame_ms=frame_ms,
                pointer=pointer,
                include_displays=include_displays,
            )
        finally:
            self._lock.release()

    # ------------------------------------------------------------------
    def _busy_result(self, pointer: dict[str, Any] | None) -> CaptureResult:
        """Another render (usually a tool capture) owns the pipeline: reuse the last frame."""
        self._inc("frames_skipped_busy")
        state = self._last_jpeg_state
        last = state.last_result if state is not None else None
        if last is None:
            left, top, right, bottom = api.get_virtual_screen_metrics()
            return CaptureResult(
                png=b"",
                width=max(1, right - left),
                height=max(1, bottom - top),
                origin_x=left,
                origin_y=top,
                scale=1.0,
                capture_width=max(1, right - left),
                capture_height=max(1, bottom - top),
                windows=[],
                failed_windows=[],
                displays=[],
                format="jpeg",
                fullscreen=True,
                timings_ms={"total": 0.0},
                pointer=pointer,
                unchanged=True,
                skipped="busy",
            )
        return dataclasses.replace(
            last,
            png=(state.last_jpeg if state is not None and state.last_jpeg else last.png),
            pointer=pointer,
            unchanged=True,
            skipped="busy",
            timings_ms={**last.timings_ms, "total": 0.0},
        )

    # ------------------------------------------------------------------
    def _render_locked(
        self,
        *,
        scale: float,
        region: list[int] | None,
        display: list[int] | None,
        max_image_size: tuple[int, int],
        output_format: str,
        jpeg_quality: int,
        budget_ms: float,
        capture_timeout: float,
        force_refresh: bool,
        input_epoch: int,
        top_max_age: float,
        background_max_age: float,
        occluded_max_age: float,
        frame_ms: float | None,
        pointer: dict[str, Any] | None,
        include_displays: bool,
    ) -> CaptureResult:
        started = time.monotonic()
        vx, vy, vw, vh = api.get_virtual_screen_metrics()
        if vw <= 0 or vh <= 0:
            raise WMISError(CAPTURE_UNAVAILABLE, "Virtual screen metrics are unavailable on this desktop.")
        displays = get_displays() if include_displays else []
        if display is not None:
            valid_indices = {item["index"] for item in get_displays()}
            for index in display:
                if index not in valid_indices:
                    raise ValueError(f"display index {index} is not available; available: {sorted(valid_indices)}")

        if region is not None:
            if len(region) != 4:
                raise ValueError("region must be [left, top, right, bottom]")
            left, top, right, bottom = (int(v) for v in region)
            if right <= left or bottom <= top:
                raise ValueError(f"Invalid region: {region}")
            if left < vx or top < vy or right > vx + vw or bottom > vy + vh:
                raise ValueError(
                    f"region {region} is outside the hidden desktop bounds [{vx}, {vy}, {vx + vw}, {vy + vh}]"
                )
        else:
            left, top, right, bottom = vx, vy, vx + vw, vy + vh

        fullscreen = region is None and display is None
        capture_width = right - left
        capture_height = bottom - top

        effective_scale = max(0.1, min(1.0, float(scale)))
        max_w, max_h = max_image_size
        if max_w > 0:
            effective_scale = min(effective_scale, max_w / capture_width)
        if max_h > 0:
            effective_scale = min(effective_scale, max_h / capture_height)
        effective_scale = max(0.05, effective_scale)
        out_width = max(1, int(round(capture_width * effective_scale)))
        out_height = max(1, int(round(capture_height * effective_scale)))
        scale_x = out_width / float(capture_width)
        scale_y = out_height / float(capture_height)
        # Each output geometry owns its scaled-bitmap cache, so a tool capture at a
        # different scale never invalidates (or gets pasted into) the preview stream.
        state = self._state_for(out_width, out_height)
        layers = state.layers

        records = self.registry.list_windows()
        windows_meta = [record.to_dict() for record in records]
        # Under sustained capture pressure, refresh windows less often instead of
        # dropping frames (adaptive, opt-out via WMIS_PREVIEW_ADAPTIVE=off). Pressure is
        # measured against the frame interval when the caller knows it, so a single
        # large window that legitimately uses most of the interval is not throttled.
        age_scale = 1.0
        if self.adaptive and self._overload > 1.0:
            age_scale = 1.0 + min(3.0, self._overload - 1.0)
        top_max_age = top_max_age * age_scale
        background_max_age = background_max_age * age_scale
        occluded_max_age = occluded_max_age * age_scale
        snapshot = {
            int(record.hwnd): (
                record.rect["left"],
                record.rect["top"],
                record.rect["right"],
                record.rect["bottom"],
                record.z_index,
                record.title,
                record.minimized,
                record.class_name,
            )
            for record in records
        }
        input_changed = int(input_epoch) != self._input_epoch
        self._input_epoch = int(input_epoch)

        # ---- plan -------------------------------------------------------
        candidates: list[dict[str, Any]] = []
        covered_above: list[tuple[int, int, int, int]] = []
        stats = {
            "captured": 0,
            "cached": 0,
            "occluded": 0,
            "deferred": 0,
            "skipped_transient": 0,
            "degraded": 0,
        }
        for record in records:  # EnumWindows order is top-to-bottom
            if record.minimized:
                continue
            if record.class_name in SKIP_CLASSES:
                continue
            rect = record.rect
            w_left, w_top, w_right, w_bottom = rect["left"], rect["top"], rect["right"], rect["bottom"]
            if w_right <= w_left or w_bottom <= w_top:
                continue
            if w_right <= left or w_left >= right or w_bottom <= top or w_top >= bottom:
                continue
            hwnd = int(record.hwnd)
            dst_w = max(1, int(round((w_right - w_left) * scale_x)))
            dst_h = max(1, int(round((w_bottom - w_top) * scale_y)))
            transient = _is_transient(record)
            layer = layers.get(hwnd)
            previous = self._prev.get(hwnd)
            changed = previous is None or previous != snapshot[hwnd]
            geometry_changed = previous is None or previous[:4] != snapshot[hwnd][:4]
            title_changed = previous is None or previous[5] != snapshot[hwnd][5]
            is_top = not candidates
            remaining = [(w_left, w_top, w_right, w_bottom)]
            for cover in covered_above:
                remaining = _subtract_rect(remaining, cover)
                if not remaining:
                    break
            occluded = not remaining
            if not occluded and _is_opaque(record):
                covered_above.append((w_left, w_top, w_right, w_bottom))

            now = time.monotonic()
            age = now - layer.captured_at if layer is not None else 1e9
            max_age = top_max_age if is_top else background_max_age
            if occluded:
                max_age = occluded_max_age
            dirty = (
                layer is None
                or layer.src_size != (w_right - w_left, w_bottom - w_top)
                or layer.dst_size != (dst_w, dst_h)
                or geometry_changed
                or title_changed
            )
            if not dirty and (force_refresh or input_changed):
                dirty = not occluded or age >= occluded_max_age
            if not dirty and age >= max_age:
                dirty = True
            if transient and layer is not None and not geometry_changed and not title_changed:
                # Transient windows are refreshed lazily; a fresh popup is captured once.
                dirty = age >= max(0.25, background_max_age)
            candidates.append(
                {
                    "record": record,
                    "hwnd": hwnd,
                    "rect": (w_left, w_top, w_right, w_bottom),
                    "dst_size": (dst_w, dst_h),
                    "transient": transient,
                    "occluded": occluded,
                    "dirty": dirty,
                    "is_top": is_top,
                    # A window without a cached layer would leave a hole in the frame, so it
                    # must never be dropped by the time budget (that produced frames that
                    # alternated between a complete and a partially composited desktop).
                    "must": layer is None,
                    "priority": (
                        0 if (geometry_changed or layer is None) else 1 if (title_changed or input_changed) else 2,
                        0 if is_top else 1,
                        record.z_index,
                    ),
                }
            )

        # ---- capture ----------------------------------------------------
        t_capture0 = time.monotonic()
        budget_s = max(0.0, float(budget_ms)) / 1000.0
        failed: list[dict[str, Any]] = []
        degraded: list[dict[str, Any]] = []
        plan = sorted((item for item in candidates if item["dirty"]), key=lambda item: item["priority"])
        must_captured = 0
        for item in plan:
            elapsed = time.monotonic() - t_capture0
            over_budget = elapsed > budget_s and stats["captured"] > 0
            # Windows without a cached layer must be captured even past the budget
            # (bounded), otherwise the frame would contain a hole where the window is.
            must_capture = bool(item["must"]) and must_captured < MAX_MUST_CAPTURES
            # Background windows must not starve behind an expensive top window: at
            # least one non-top refresh per BACKGROUND_FLOOR_S, budget or not.
            floor_due = (
                not item["is_top"]
                and (time.monotonic() - self._last_background_at) >= BACKGROUND_FLOOR_S
            )
            if over_budget and not force_refresh and not must_capture and not floor_due:
                stats["deferred"] += 1
                continue
            if must_capture:
                must_captured += 1
            record: WindowRecord = item["record"]
            hwnd = item["hwnd"]
            w_left, w_top, w_right, w_bottom = item["rect"]
            src_w, src_h = w_right - w_left, w_bottom - w_top
            outcome = self.capturer.capture(hwnd, src_w, src_h, timeout=capture_timeout)
            self._inc("capture_attempts")
            if not item["is_top"]:
                self._last_background_at = time.monotonic()
            if outcome.ok and outcome.view is not None:
                image = _bgra_to_rgb(outcome.view, item["dst_size"][0], item["dst_size"][1])
                previous_layer = layers.get(hwnd)
                resized = previous_layer is None or previous_layer.src_size != (src_w, src_h)
                if _is_chromium_top_level(record) and _looks_uniform(image):
                    if resized:
                        # Chromium can answer PrintWindow with a flat surface while it has
                        # not repainted yet at a new geometry (or right after creation). One
                        # short retry replaces that transient; whatever comes back is used,
                        # so a window that really is flat is still shown.
                        time.sleep(UNIFORM_RETRY_DELAY_S)
                        retry = self.capturer.capture(hwnd, src_w, src_h, timeout=capture_timeout)
                        self._inc("capture_attempts")
                        self._inc("capture_uniform_retry")
                        if retry.ok and retry.view is not None:
                            image = _bgra_to_rgb(retry.view, item["dst_size"][0], item["dst_size"][1])
                    elif previous_layer is not None and not _looks_uniform(previous_layer.image):
                        # Tripwire only (the picture is never rejected on content): a Chromium
                        # window that suddenly collapses to one flat colour while its geometry
                        # is unchanged would mean an un-composited surface.
                        self._inc("capture_uniform_chromium")
                layers[hwnd] = _Layer(
                    hwnd=hwnd,
                    src_size=(src_w, src_h),
                    dst_size=item["dst_size"],
                    image=image,
                    fingerprint=_fingerprint(image),
                    # Age is measured from the start of the frame that captured the bitmap:
                    # a capture that consumes most of the frame interval must still count as
                    # one frame old when the next frame is planned.
                    captured_at=started,
                )
                stats["captured"] += 1
                continue
            # A failed capture never replaces a valid bitmap: the last good layer stays
            # and the window is reported as degraded so the monitor can mark it.
            reason = getattr(outcome, "reason", "") or "capture_failed"
            if item["transient"]:
                stats["skipped_transient"] += 1
                continue
            if reason in {"geometry_changed", "gone", "not_visible"}:
                # The window moved or vanished mid-capture: keep the cached bitmap.
                stats["degraded"] += 1
                degraded.append({"hwnd": hwnd, "title": record.title, "reason": reason})
                continue
            self._inc("capture_failed_kept_last")
            stats["degraded"] += 1
            degraded.append({"hwnd": hwnd, "title": record.title, "reason": f"capture_failed:{reason}"})
            failed.append(
                {
                    "window_id": record.window_id,
                    "hwnd": record.hwnd,
                    "title": record.title,
                    "reason": f"capture failed: {reason}",
                }
            )
        t_capture = time.monotonic() - t_capture0

        # ---- compose ----------------------------------------------------
        t_compose0 = time.monotonic()
        canvas = np.zeros((out_height, out_width, 3), dtype=np.uint8)
        rendered_any = False
        signature_parts: list[Any] = [out_width, out_height]
        live_hwnds: set[int] = set()
        missing_windows: list[dict[str, Any]] = []
        for item in reversed(candidates):  # paint bottom-to-top
            record = item["record"]
            hwnd = item["hwnd"]
            live_hwnds.add(hwnd)
            w_left, w_top, _w_right, _w_bottom = item["rect"]
            dst_w, dst_h = item["dst_size"]
            layer = layers.get(hwnd)
            image: np.ndarray | None = None
            pasted_scaled = False
            if layer is not None and layer.dst_size == (dst_w, dst_h):
                image = layer.image
            elif layer is not None and self.adaptive:
                # Geometry changed but the capture was deferred/torn: scale the cached
                # bitmap as a short transition instead of leaving a hole.
                image = _resize_rgb(layer.image, dst_w, dst_h)
                pasted_scaled = True
                degraded.append({"hwnd": hwnd, "title": record.title, "reason": "stale_scaled"})
                stats["degraded"] += 1
            if image is not None:
                x = int(round((w_left - left) * scale_x))
                y = int(round((w_top - top) * scale_y))
                if _paste(canvas, image, x, y):
                    rendered_any = True
                    signature_parts.append(
                        (
                            hwnd,
                            dst_w,
                            dst_h,
                            x,
                            y,
                            layer.fingerprint if layer else b"",
                            "scaled" if pasted_scaled else "exact",
                        )
                    )
                if item["occluded"]:
                    stats["occluded"] += 1
                elif not item["dirty"]:
                    stats["cached"] += 1
            else:
                # Nothing to paste: the window is a hole in this frame.
                stats["degraded"] += 1
                stats["missing"] = stats.get("missing", 0) + 1
                missing_windows.append({"hwnd": hwnd, "title": record.title, "reason": "no_bitmap"})
        t_compose = time.monotonic() - t_compose0

        # Drop layers of windows that no longer exist.
        for hwnd in list(layers):
            if hwnd not in live_hwnds and hwnd not in snapshot:
                layers.pop(hwnd, None)
        self._prev = snapshot

        non_minimized = [record for record in records if not record.minimized]
        if non_minimized and not rendered_any:
            raise WMISError(
                CAPTURE_UNAVAILABLE,
                "PrintWindow failed for every visible window in the hidden desktop.",
                details={"failed_windows": failed, "degraded_windows": degraded + missing_windows},
            )

        # ---- encode -----------------------------------------------------
        t_encode0 = time.monotonic()
        fmt = "JPEG" if output_format.lower() in {"jpeg", "jpg"} else "PNG"
        signature = tuple(signature_parts)
        unchanged = False
        if fmt == "JPEG":
            # Reuse the previous JPEG only when the frame is provably identical: every
            # pasted bitmap contributes a content hash, and degraded (scaled) transitions
            # are never treated as unchanged.
            reusable = (
                state.last_signature == signature
                and state.last_jpeg is not None
                and not degraded
            )
            if reusable:
                payload = state.last_jpeg
                unchanged = True
                self._inc("frames_unchanged")
            else:
                buffer = io.BytesIO()
                Image.fromarray(canvas, "RGB").save(
                    buffer, format="JPEG", quality=int(jpeg_quality), optimize=False, subsampling=1
                )
                payload = buffer.getvalue()
                state.last_signature = signature
                state.last_jpeg = payload
                self._last_jpeg_state = state
            out_format = "jpeg"
        else:
            buffer = io.BytesIO()
            Image.fromarray(canvas, "RGB").save(buffer, format="PNG")
            payload = buffer.getvalue()
            out_format = "png"
        t_encode = time.monotonic() - t_encode0
        t_total = time.monotonic() - started

        # Adaptive pressure signal: how much of the frame interval the capture phase used.
        pressure_budget_s = (float(frame_ms) / 1000.0) if frame_ms and frame_ms > 0 else budget_s
        if pressure_budget_s > 0:
            pressure = min(4.0, t_capture / pressure_budget_s)
            self._overload = 0.7 * self._overload + 0.3 * pressure
            self._set("capture_pressure", round(self._overload, 3))
        if missing_windows:
            self._inc("frames_with_missing_windows")
        self._observe("capture", t_capture * 1000)
        self._observe("encode", t_encode * 1000)
        self._inc("frames_rendered")
        if t_capture > budget_s and stats["captured"] > 0:
            self._inc("frames_over_budget")

        result = CaptureResult(
            png=payload,
            width=out_width,
            height=out_height,
            origin_x=left,
            origin_y=top,
            scale=effective_scale,
            capture_width=capture_width,
            capture_height=capture_height,
            windows=windows_meta,
            failed_windows=failed,
            displays=displays,
            format=out_format,
            fullscreen=fullscreen,
            degraded_windows=degraded + missing_windows,
            capture_stats=stats,
            unchanged=unchanged,
            pointer=pointer,
            timings_ms={
                "capture": round(t_capture * 1000, 1),
                "compose": round(t_compose * 1000, 1),
                "encode": round(t_encode * 1000, 1),
                "total": round(t_total * 1000, 1),
                # Legacy keys kept for the monitor diagnostics panel.
                "printwindow": round(t_capture * 1000, 1),
                "overlay": 0.0,
                "resize": 0.0,
                "paste": round(t_compose * 1000, 1),
            },
        )
        if fmt == "JPEG":
            state.last_result = result
            self._last_jpeg_state = state
        return result

    # ------------------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "output_states": len(self._states),
                "layers": sum(len(item.layers) for item in self._states.values()),
                "capture_pressure": round(self._overload, 3),
                "capturer": self.capturer.stats() if hasattr(self.capturer, "stats") else {},
            }


def compose_frame(
    registry: WindowRegistry,
    *,
    scale: float = 1.0,
    region: list[int] | None = None,
    display: list[int] | None = None,
    max_image_size: tuple[int, int] = (1920, 1080),
    output_format: str = "png",
    jpeg_quality: int = 70,
) -> CaptureResult:
    """Compatibility wrapper: one uncached, fully refreshed frame.

    The worker uses :class:`RenderPipeline` directly; this entry point keeps the
    historical signature working for callers that do not need caching.
    """
    pipeline = RenderPipeline(registry, LegacyCapturer(), diag=None, adaptive=False)
    return pipeline.render(
        scale=scale,
        region=region,
        display=display,
        max_image_size=max_image_size,
        output_format=output_format,
        jpeg_quality=jpeg_quality,
        budget_ms=30_000.0,
        capture_timeout=15.0,
        force_refresh=True,
    )


def window_summary(windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "window_id": w.get("window_id"),
            "title": w.get("title"),
            "class_name": w.get("class_name"),
            "pid": w.get("pid"),
            "process_name": w.get("process_name"),
            "rect": w.get("rect"),
            "minimized": w.get("minimized"),
        }
        for w in windows
    ]


__all__ = [
    "CaptureResult",
    "LegacyCapturer",
    "RenderPipeline",
    "WindowRecord",
    "WindowRegistry",
    "compose_frame",
    "get_displays",
    "window_summary",
]
