"""Worker process entry point: runs inside the hidden Win32 desktop."""

from __future__ import annotations

import argparse
import os
import logging
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from windows_mcp_isolated.bridge.frames import FrameChannelWriter
from windows_mcp_isolated.bridge.pipe import PipeTransport, connect_pipe, connect_worker_pipes
from windows_mcp_isolated.bridge.protocol import KIND_JSON
from windows_mcp_isolated.errors import (
    INVALID_ARGUMENT,
    WMISError,
)
from windows_mcp_isolated.runtime import desktop_api as api
from windows_mcp_isolated.runtime.capture import LegacyCapturer, RenderPipeline, get_displays
from windows_mcp_isolated.runtime.capture_service import CaptureService
from windows_mcp_isolated.runtime.diagnostics import Diagnostics
from windows_mcp_isolated.runtime.launch import launch_application
from windows_mcp_isolated.runtime.windows import WindowRegistry

logger = logging.getLogger("wmis.worker")

# Frames slower than this are logged at INFO so stalls are visible without per-frame noise.
SLOW_FRAME_MS = 250.0
DIAG_SUMMARY_INTERVAL_S = 5.0

# Preview capture tuning: a hung window must never eat a whole frame, and the
# capture phase may only use part of the frame interval. The per-window deadline
# is generous enough for a maximized 2560x1600 Chromium window on a busy machine
# (measured p50 ~55-85 ms, p95 ~130 ms, occasional outliers around 500 ms) so a
# healthy-but-slow window is not killed and quarantined.
PREVIEW_CAPTURE_TIMEOUT_S = 1.0
PREVIEW_BUDGET_FRACTION = 0.6
TOOL_CAPTURE_TIMEOUT_S = 1.5
TOOL_BUDGET_MS = 2500.0
# Identical frames may be pushed at a reduced rate (opt-in, see
# WMIS_PREVIEW_UNCHANGED_INTERVAL_MS): the picture cannot change, so the remaining
# bandwidth is better spent on frames that do. The default (0) keeps pushing every
# frame so the monitor's fresh-frame rate matches the configured target.
def _unchanged_interval() -> float:
    try:
        return max(0.0, float(os.environ.get("WMIS_PREVIEW_UNCHANGED_INTERVAL_MS", "0")) / 1000.0)
    except Exception:
        return 0.0


def _select_active_hwnd(foreground: int, last_focus: int, window_hwnds: list[int]) -> int:
    """Pick the isolated desktop's active window from frame metadata sources.

    Prefer the foreground window of the hidden desktop, then the last window that
    received AI input (App switch / click / type), then the topmost visible window.
    """
    hwnds = [int(h) for h in window_hwnds if h]
    for candidate in (int(foreground or 0), int(last_focus or 0)):
        if candidate and candidate in hwnds:
            return candidate
    return hwnds[0] if hwnds else 0


class WorkerRuntime:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.registry = WindowRegistry()
        self.actual_desktop = api.get_current_desktop_name()
        self.runtime_dir = Path(args.runtime_dir).expanduser().resolve()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        helper_enabled = os.environ.get("WMIS_CAPTURE_HELPER", "on").strip().lower() not in {
            "0",
            "false",
            "off",
            "no",
            "none",
            "disabled",
        }
        self.config = {
            "screenshot_scale": float(os.environ.get("WMIS_SCREENSHOT_SCALE", "1.0")),
            "max_image_size": _parse_size(os.environ.get("WMIS_MAX_IMAGE_SIZE", "1920x1080")),
            "launch_timeout": float(os.environ.get("WMIS_LAUNCH_TIMEOUT", "15")),
            "browser_cdp": os.environ.get("WMIS_BROWSER_CDP", "auto").lower(),
            "uia_timeout": float(os.environ.get("WMIS_UIA_TIMEOUT", "30")),
            "preview_jpeg_quality": int(os.environ.get("WMIS_PREVIEW_JPEG_QUALITY", "70")),
            "preview_max_width": int(os.environ.get("WMIS_PREVIEW_MAX_WIDTH", "0")),
            "capture_helper": helper_enabled,
            "preview_adaptive": os.environ.get("WMIS_PREVIEW_ADAPTIVE", "on").strip().lower()
            not in {"0", "false", "off", "no", "none", "disabled"},
        }
        from windows_mcp_isolated.runtime.clipboard import PrivateClipboard

        self.clipboard = PrivateClipboard()
        from windows_mcp_isolated.runtime.uia import UiaService
        from windows_mcp_isolated.runtime.input_router import InputRouter

        self.uia = UiaService()
        self.input_router = InputRouter(self.registry, self.uia)
        self.input_router.cdp_reconnect = self._reconnect_cdp
        self.input_router.cdp_follow_window = self._switch_cdp_to_active_window
        self._last_focus_hwnd: int = 0
        self._cdp = None
        self._cdp_profile: str | None = None
        self._cdp_last_error: str | None = None
        self._preview_active = False
        self._preview_lock = threading.RLock()
        self._last_target_follow_at: float = 0.0
        self._input_epoch = 0
        self._preview_fps = 10.0
        self._preview_max_size: tuple[int, int] = (1920, 1080)
        self._preview_quality = int(os.environ.get("WMIS_PREVIEW_JPEG_QUALITY", "70"))
        self._preview_push_event = threading.Event()
        self.diag = Diagnostics()
        self._last_diag_summary_at = 0.0
        self.capture_service = CaptureService(
            desktop_name=str(args.desktop_name),
            runtime_dir=self.runtime_dir,
            session_id=str(args.session_id),
            diag=self.diag,
            enabled=helper_enabled,
        )
        capturer: Any = self.capture_service if helper_enabled else LegacyCapturer()
        self.pipeline = RenderPipeline(
            self.registry,
            capturer,
            diag=self.diag,
            adaptive=bool(self.config["preview_adaptive"]),
        )

    def _active_hwnd(self) -> int:
        """Current AI-active window on the hidden desktop (for the monitor window dropdown)."""
        try:
            foreground = int(api.get_foreground_window() or 0)
        except Exception:
            foreground = 0
        try:
            hwnds = [int(record.hwnd) for record in self.registry.list_windows()]
        except Exception:
            hwnds = []
        last_focus = int(self._last_focus_hwnd or 0)
        if last_focus and hwnds and last_focus not in hwnds:
            try:
                if api.is_window(last_focus):
                    hwnds.append(last_focus)
            except Exception:
                pass
        return _select_active_hwnd(foreground, last_focus, hwnds)

    def diagnostics(self) -> dict[str, Any]:
        """Counters + latency samples for the render pipeline (read-only, cheap)."""
        data = self.diag.snapshot()
        data["preview_active"] = bool(self._preview_active)
        data["cdp_attached"] = self._cdp is not None
        data["cdp_last_error"] = self._cdp_last_error
        data["capture"] = self.capture_service.stats()
        data["pipeline"] = self.pipeline.stats()
        return data

    def _maybe_log_diag_summary(self) -> None:
        now = time.monotonic()
        if now - self._last_diag_summary_at < DIAG_SUMMARY_INTERVAL_S:
            return
        self._last_diag_summary_at = now
        snap = self.diag.snapshot()
        counters = snap["counters"]
        if not counters.get("preview_frames"):
            return
        frame = snap["latency_ms"].get("frame") or {}
        capture = snap["latency_ms"].get("capture") or {}
        logger.info(
            "preview diag frames=%s unchanged=%s busy=%s dropped=%s timeouts=%s quarantined=%s "
            "frame_ms(p50/p95/max)=%s/%s/%s capture_ms(p50/p95)=%s/%s",
            counters.get("preview_frames", 0),
            counters.get("frames_unchanged", 0),
            counters.get("frames_skipped_busy", 0),
            counters.get("preview_requests_dropped", 0),
            counters.get("capture_timeouts", 0),
            snap["gauges"].get("quarantined_windows", 0),
            frame.get("p50"),
            frame.get("p95"),
            frame.get("max"),
            capture.get("p50"),
            capture.get("p95"),
        )

    def desktop_matches(self) -> bool:
        return self.actual_desktop.lower() == self.args.desktop_name.lower()

    def hello(self) -> dict[str, Any]:
        return {
            "type": "hello",
            "protocol": 1,
            "token": self.args.token,
            "session_id": self.args.session_id,
            "pid": api.kernel32.GetCurrentProcessId(),
            "desktop_name": self.actual_desktop,
            "expected_desktop": self.args.desktop_name,
            "desktop_ok": self.desktop_matches(),
            "capabilities": {
                "hidden_desktop": self.desktop_matches(),
                "printwindow_capture": True,
                "uia": True,
                "preview": True,
                "preview_fullscreen": True,
                "preview_input": True,
                "cdp": self.config["browser_cdp"] != "off",
                "clipboard": True,
            },
        }

    def handle(self, method: str, params: dict[str, Any]) -> Any:
        if method in {"input.click", "input.type", "input.scroll", "input.move", "input.shortcut", "app.control", "app.launch"}:
            self.input_router.chrome_input_counter += 1
            self._input_epoch += 1
        elif method == "preview.input":
            # Hover moves must not invalidate every cached window bitmap; real input does.
            passive = str(params.get("action") or "") == "pointer" and str(params.get("event") or "") == "move"
            if not passive:
                self._input_epoch += 1
        if method == "ping":
            return {"pong": True, "pid": api.kernel32.GetCurrentProcessId(), "desktop": self.actual_desktop}
        if method == "session.info":
            vx, vy, vw, vh = api.get_virtual_screen_metrics()
            return {
                "pid": api.kernel32.GetCurrentProcessId(),
                "desktop_name": self.actual_desktop,
                "expected_desktop": self.args.desktop_name,
                "desktop_ok": self.desktop_matches(),
                "virtual_screen": {"x": vx, "y": vy, "width": vw, "height": vh},
                "dpi": get_displays()[0]["effective_dpi"],
                "displays": get_displays(),
                "windows": self.registry.windows_dict(),
                "capabilities": self.hello()["capabilities"],
            }
        if method == "display.inventory":
            return get_displays()
        if method == "windows.list":
            return self.registry.windows_dict()
        if method == "capture.compose":
            started = time.monotonic()
            scale = float(params.get("scale", self.config["screenshot_scale"]))
            region = params.get("region")
            display = params.get("display")
            max_size = params.get("max_image_size")
            if max_size is not None:
                max_size = (int(max_size[0]), int(max_size[1]))
            else:
                max_size = self.config["max_image_size"]
            result = self.pipeline.render(
                scale=scale,
                region=region,
                display=display,
                max_image_size=max_size,
                output_format="png",
                budget_ms=TOOL_BUDGET_MS,
                capture_timeout=TOOL_CAPTURE_TIMEOUT_S,
                # Tools must see the current desktop: refresh every visible window.
                force_refresh=True,
                input_epoch=self._input_epoch,
                pointer=self.input_router.ai_pointer_state(),
                include_displays=True,
            )
            result.active_hwnd = self._active_hwnd()
            elapsed_ms = (time.monotonic() - started) * 1000
            self.diag.inc("tool_captures")
            self.diag.observe("compose", elapsed_ms)
            if result.degraded_windows:
                self.diag.inc("tool_captures_degraded")
                logger.info("capture.compose degraded windows=%s", result.degraded_windows)
            if elapsed_ms >= SLOW_FRAME_MS:
                logger.info("capture.compose slow ms=%.1f timings=%s", elapsed_ms, result.timings_ms)
            return result
        if method == "uia.snapshot":
            if params.get("use_dom"):
                return self._dom_snapshot(params)
            return self.uia.snapshot(self.registry, **params)
        if method == "state.probe":
            if params.get("use_dom"):
                return self._dom_probe(params)
            return self.uia.probe(self.registry, **params)
        if method == "input.click":
            self._last_focus_hwnd = self.input_router.click(**params)
            return {"ok": True, "focused_hwnd": self._last_focus_hwnd}
        if method == "input.type":
            result = self.input_router.type_text(last_focus_hwnd=self._last_focus_hwnd, **params)
            if result.get("hwnd"):
                self._last_focus_hwnd = int(result["hwnd"])
            return result
        if method == "input.scroll":
            return self.input_router.scroll(last_focus_hwnd=self._last_focus_hwnd, **params)
        if method == "input.move":
            return self.input_router.move(last_focus_hwnd=self._last_focus_hwnd, **params)
        if method == "input.shortcut":
            return self.input_router.shortcut(last_focus_hwnd=self._last_focus_hwnd, **params)
        if method == "app.launch":
            result = launch_application(
                mode=params.get("mode", "launch"),
                registry=self.registry,
                desktop_name=self.args.desktop_name,
                runtime_dir=self.runtime_dir,
                session_id=self.args.session_id,
                browser_cdp=self.config["browser_cdp"],
                timeout=float(params.get("timeout", self.config["launch_timeout"])),
                name=params.get("name"),
                executable=params.get("executable"),
                args=params.get("args"),
                cwd=params.get("cwd"),
            )
            if result.get("browser") and result.get("profile") and self.config["browser_cdp"] != "off":
                result["cdp"] = self._attach_browser_cdp(result["profile"], float(params.get("timeout", self.config["launch_timeout"])))
            return result
        if method == "preview.input":
            # Keep the input hot path free of UIA/tab-follow work: blocking here would
            # queue every mouse move behind a several-hundred-ms UIA query.
            result = self.input_router.preview_input(params)
            if (
                isinstance(result, dict)
                and str(params.get("action") or "") == "window"
                and result.get("op") == "activate"
                and result.get("hwnd")
            ):
                # The monitor window switcher activated a window: keep active_hwnd in sync.
                try:
                    self._last_focus_hwnd = int(result["hwnd"])
                except Exception:
                    pass
            return result
        if method == "preview.start":
            return self.set_preview_active(True, params)
        if method == "preview.stop":
            return self.set_preview_active(False)
        if method == "preview.capture":
            return self.preview_capture(params)
        if method == "preview.diagnostics":
            return self.diagnostics()
        if method == "preview.configure":
            return self.configure_preview(params)
        if method == "cdp.status":
            return self._cdp_status()
        if method == "cdp.attach":
            return self._attach_browser_cdp_by_port(int(params["port"]))
        if method == "cdp.detach":
            self._detach_cdp()
            return {"attached": False}
        if method == "app.control":
            return self._app_control(params)
        if method == "clipboard.get":
            return {"text": self.clipboard.get()}
        if method == "clipboard.set":
            text = params.get("text")
            if text is None:
                raise ValueError("text is required for clipboard set")
            self.clipboard.set(str(text))
            return {"text": str(text)}
        if method == "session.shutdown":
            return {"shutting_down": True}
        raise WMISError(INVALID_ARGUMENT, f"Unknown worker method: {method}")

    # ------------------------------------------------------------------
    # Preview (on-demand full-screen capture)
    # ------------------------------------------------------------------
    def _preview_stream_dims(self, params: dict[str, Any] | None = None) -> tuple[int, int]:
        params = params or {}
        width = int(params.get("max_width") or self.config["preview_max_width"] or 1920)
        height = int(params.get("max_height") or 0)
        if height <= 0:
            height = int(width * 0.75)
        return max(64, min(1920, width)), max(64, min(1200, height))

    def set_preview_active(self, active: bool, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        with self._preview_lock:
            self._preview_active = bool(active)
            if not active:
                self._preview_push_event.clear()
                return {"ok": True, "preview_active": False}
            try:
                self._preview_fps = max(1.0, min(30.0, float(params.get("fps") or self._preview_fps)))
            except Exception:
                pass
            try:
                max_width, max_height = self._preview_stream_dims(params)
                self._preview_max_size = (max_width, max_height)
            except Exception:
                pass
            try:
                self._preview_quality = int(params.get("quality") or self.config["preview_jpeg_quality"])
            except Exception:
                pass
            # Pre-warm the capture helper so the first frame does not pay process startup.
            try:
                self.capture_service.ensure_started()
            except Exception as exc:
                logger.warning("capture helper pre-warm failed: %s", exc)
            # Caches are intentionally kept: preview.start happens on every viewer
            # (re)activation, and wiping the layers made the first frame after a restart
            # miss windows that the budget deferred (a hole that alternated with the
            # complete picture).
            self._preview_push_event.set()
            return {"ok": True, "preview_active": True, "cdp_attached": self._cdp is not None}

    def configure_preview(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Update the pushed-frame geometry/quality without restarting the preview."""
        params = params or {}
        with self._preview_lock:
            try:
                if params.get("fps"):
                    self._preview_fps = max(1.0, min(30.0, float(params["fps"])))
            except Exception:
                pass
            try:
                if params.get("max_width"):
                    self._preview_max_size = self._preview_stream_dims(params)
            except Exception:
                pass
            try:
                if params.get("quality"):
                    self._preview_quality = int(params["quality"])
            except Exception:
                pass
            # Resolution changes use their own per-geometry cache; no reset needed.
            return {
                "ok": True,
                "max_size": list(self._preview_max_size),
                "fps": self._preview_fps,
                "quality": self._preview_quality,
            }

    def preview_capture(self, params: dict[str, Any] | None = None):
        started = time.monotonic()
        try:
            result = self._preview_capture_impl(params)
        except Exception as exc:
            self.diag.inc("preview_capture_errors")
            self.diag.set("preview_last_error", f"{type(exc).__name__}: {exc}"[:300])
            logger.warning("preview capture failed after %.1f ms: %s", (time.monotonic() - started) * 1000, exc)
            raise
        elapsed_ms = (time.monotonic() - started) * 1000
        self.diag.inc("preview_frames")
        self.diag.observe("frame", elapsed_ms)
        timings = result.timings_ms or {}
        if elapsed_ms >= SLOW_FRAME_MS:
            logger.info("preview frame slow ms=%.1f timings=%s stats=%s", elapsed_ms, timings, result.capture_stats)
        else:
            logger.debug("preview frame ms=%.1f timings=%s stats=%s", elapsed_ms, timings, result.capture_stats)
        self._maybe_log_diag_summary()
        return result

    def _preview_capture_impl(self, params: dict[str, Any] | None = None):
        params = params or {}
        max_size = params.get("max_image_size") or [self.config["preview_max_width"] or 1920, 1080]
        try:
            max_w, max_h = int(max_size[0]), int(max_size[1])
        except Exception:
            max_w, max_h = self.config["preview_max_width"] or 1920, 1080
        quality = int(params.get("jpeg_quality") or self.config["preview_jpeg_quality"])
        budget_ms = max(20.0, 1000.0 / max(1.0, self._preview_fps) * PREVIEW_BUDGET_FRACTION)
        result = self.pipeline.render(
            scale=1.0,
            region=None,
            display=None,
            max_image_size=(max_w, max_h),
            output_format="jpeg",
            jpeg_quality=quality,
            budget_ms=budget_ms,
            capture_timeout=PREVIEW_CAPTURE_TIMEOUT_S,
            force_refresh=False,
            input_epoch=self._input_epoch,
            # The topmost window is the one the user is looking at: refresh it on every
            # frame of the target rate (the adaptive pressure signal still stretches it
            # when captures are slow). The age is slightly below the frame interval so a
            # jittery frame clock does not skip every other refresh.
            top_max_age=0.8 / max(1.0, self._preview_fps),
            frame_ms=1000.0 / max(1.0, self._preview_fps),
            pointer=self.input_router.ai_pointer_state(),
            # Never block a preview frame behind a tool capture: reuse the last frame instead.
            lock_timeout=0.0,
            include_displays=False,
        )
        # Full-screen flag is guaranteed by region=None/display=None.
        result.fullscreen = True
        result.pointer = self.input_router.ai_pointer_state()
        result.active_hwnd = self._active_hwnd()
        return result

    def handle_preview(self, method: str, params: dict[str, Any]) -> Any:
        if method == "preview.start":
            return self.set_preview_active(True, params)
        if method == "preview.stop":
            return self.set_preview_active(False)
        if method == "preview.capture":
            return self.preview_capture(params)
        raise WMISError(INVALID_ARGUMENT, f"Unknown preview method: {method}")

    # ------------------------------------------------------------------
    # Browser CDP
    # ------------------------------------------------------------------
    def _attach_browser_cdp(self, profile: str, timeout: float) -> dict[str, Any]:
        from pathlib import Path as _Path

        port_file = _Path(profile) / "DevToolsActivePort"
        deadline = time.monotonic() + max(3.0, min(15.0, timeout))
        while time.monotonic() < deadline:
            if port_file.is_file():
                break
            time.sleep(0.1)
        if not port_file.is_file():
            self._cdp_last_error = f"DevToolsActivePort not found in {profile}"
            return {"attached": False, "error": self._cdp_last_error}
        try:
            first_line = port_file.read_text(encoding="utf-8").splitlines()[0].strip()
            port = int(first_line)
        except Exception as exc:
            self._cdp_last_error = f"Invalid DevToolsActivePort: {exc}"
            return {"attached": False, "error": self._cdp_last_error}
        result = self._attach_browser_cdp_by_port(port, timeout=timeout)
        result["port"] = port
        self._cdp_profile = profile
        return result

    def _attach_browser_cdp_by_port(self, port: int, timeout: float = 10.0, target_id: str | None = None) -> dict[str, Any]:
        from windows_mcp_isolated.runtime.cdp import CdpSession

        self._detach_cdp()
        try:
            cdp = CdpSession.attach(port, timeout=timeout, target_id=target_id)
            geo = cdp.screen_geometry(refresh=True)
        except Exception as exc:
            self._cdp_last_error = str(exc)
            return {"attached": False, "error": self._cdp_last_error, "port": port}
        self._cdp = cdp
        self.input_router.cdp = cdp
        self.input_router._last_focus_source = "window"
        self._cdp_last_error = None
        return {
            "attached": True,
            "port": port,
            "title": cdp.metrics.get("title", ""),
            "url": cdp.metrics.get("url", ""),
            "geometry": geo,
        }

    @staticmethod
    def _titles_match(selected: str, target_title: str) -> bool:
        def _norm(value: str) -> str:
            return " ".join(str(value or "").replace("…", " ").replace("...", " ").split()).strip().lower()

        a, b = _norm(selected), _norm(target_title)
        if not a or not b:
            return False
        if a == b or a in b or b in a:
            return True
        # Browser tab labels may be truncated with an ellipsis; compare a safe prefix.
        prefix = min(len(a), len(b), 8)
        return prefix >= 4 and a[:prefix] == b[:prefix]

    def _active_browser_target(self, port: int) -> dict[str, Any] | None:
        """Resolve the CDP page target matching the browser's selected tab (main STA thread)."""
        try:
            browser = self._browser_window()
            if browser is None:
                return None
            selected = self.uia.selected_tab_name(browser.hwnd, timeout=0.2)
            if not selected:
                return None
            from windows_mcp_isolated.runtime.cdp import _http_json

            targets = _http_json(port, "/json/list", timeout=1.0)
            pages = [
                item
                for item in targets
                if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl")
            ]
            for page in pages:
                if self._titles_match(selected, str(page.get("title") or "")):
                    return page
            return None
        except Exception:
            return None

    def _follow_active_cdp_target(self, *, force: bool = False) -> bool:
        """Re-attach CDP when the user switches the browser's active tab."""
        cdp = self._cdp
        if cdp is None:
            return False
        now = time.monotonic()
        if not force and (now - self._last_target_follow_at) < 1.5:
            return False
        self._last_target_follow_at = now
        try:
            port = int(cdp.port)
        except Exception:
            return False
        target = self._active_browser_target(port)
        if target is None:
            return False
        current_id = str((cdp.target or {}).get("id") or "")
        target_id = str(target.get("id") or "")
        if not target_id or target_id == current_id:
            return False
        result = self._attach_browser_cdp_by_port(port, timeout=2.0, target_id=target_id)
        return bool(result.get("attached"))

    def _switch_cdp_to_active_window(self) -> bool:
        """Re-attach CDP to the topmost browser window's selected page, if it differs."""
        cdp = self._cdp
        if cdp is None:
            return False
        try:
            port = int(cdp.port)
        except Exception:
            return False
        target = self._active_browser_target(port)
        if target is None:
            return False
        target_id = str(target.get("id") or "")
        current_id = str((cdp.target or {}).get("id") or "")
        if target_id and target_id == current_id:
            return True
        result = self._attach_browser_cdp_by_port(port, timeout=2.0, target_id=target_id)
        return bool(result.get("attached"))

    def _reconnect_cdp(self) -> bool:
        """Reconnect CDP to the current foreground page target after a timeout/close."""
        cdp = self._cdp
        if cdp is None:
            return False
        try:
            port = int(cdp.port)
        except Exception:
            return False
        self._cdp_last_error = None
        active = self._active_browser_target(port)
        target_id = str(active.get("id") or "") if active else None
        try:
            result = self._attach_browser_cdp_by_port(port, timeout=2.5, target_id=target_id)
        except Exception as exc:
            self._cdp_last_error = str(exc)
            return False
        if not result.get("attached"):
            self._cdp_last_error = str(result.get("error") or "CDP reconnect failed")
            return False
        return True

    def _detach_cdp(self) -> None:
        cdp, self._cdp = self._cdp, None
        self.input_router.cdp = None
        self.input_router._last_focus_source = "window"
        self.input_router._last_cdp_geometry = {}
        if cdp is not None:
            try:
                cdp.close()
            except Exception:
                pass

    def _cdp_status(self) -> dict[str, Any]:
        if self._cdp is None:
            return {"attached": False, "last_error": self._cdp_last_error, "profile": self._cdp_profile}
        try:
            geo = self._cdp.screen_geometry(refresh=True)
        except Exception as exc:
            self._cdp_last_error = str(exc)
            return {"attached": True, "error": str(exc)}
        return {
            "attached": True,
            "port": self._cdp.port,
            "url": self._cdp.metrics.get("url", ""),
            "title": self._cdp.metrics.get("title", ""),
            "geometry": geo,
            "profile": self._cdp_profile,
        }

    def _browser_window(self, geo: dict[str, Any] | None = None):
        candidates = [
            w for w in self.registry.list_windows()
            if w.class_name.startswith("Chrome_WidgetWin") and not w.minimized
        ]
        if not candidates:
            return None
        unowned = [w for w in candidates if not api.get_window_owner(w.hwnd)]
        if unowned:
            candidates = unowned
        if geo and geo.get("width", 0) > 0 and geo.get("height", 0) > 0:
            cx1 = int(geo["origin_x"])
            cy1 = int(geo["origin_y"])
            cx2 = cx1 + int(geo["width"])
            cy2 = cy1 + int(geo["height"])

            def overlap(win) -> int:
                r = win.rect
                ox = max(0, min(cx2, r["right"]) - max(cx1, r["left"]))
                oy = max(0, min(cy2, r["bottom"]) - max(cy1, r["top"]))
                return ox * oy

            best = max(candidates, key=overlap)
            if overlap(best) > 0:
                return best
        # No geometry reference (e.g. resolving the active target): EnumWindows order is
        # z-order top-to-bottom, so the first unowned browser window is the topmost one.
        if geo is None:
            return candidates[0]
        return max(candidates, key=lambda w: w.rect["width"] * w.rect["height"])

    def _dom_snapshot(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._cdp is None:
            raise WMISError("UNSUPPORTED_INTERACTION", "use_dom=True requires an attached browser CDP session; launch a browser with browser_cdp enabled first.")
        snap = self._cdp.dom_snapshot()
        geo = snap["geometry"]
        origin_x = int(geo["origin_x"])
        origin_y = int(geo["origin_y"])
        dpr = float(geo["dpr"] or 1.0)
        browser_win = self._browser_window(geo)
        windows = self.registry.windows_dict()
        elements: list[dict[str, Any]] = []
        texts: list[dict[str, Any]] = []
        max_nodes = max(50, min(2000, int(params.get("max_nodes", 600))))
        raw_elements = snap.get("elements") or []
        interactive_tags = {"a", "button", "input", "textarea", "select", "summary"}
        text_tags = {"h1", "h2", "h3", "h4", "p", "li", "label"}
        for idx, item in enumerate(raw_elements[:max_nodes]):
            rect_css = item.get("rect") or {}
            left = origin_x + int(round(float(rect_css.get("x", 0)) * dpr))
            top = origin_y + int(round(float(rect_css.get("y", 0)) * dpr))
            width = int(round(float(rect_css.get("w", 0)) * dpr))
            height = int(round(float(rect_css.get("h", 0)) * dpr))
            if width <= 0 or height <= 0:
                continue
            tag = str(item.get("tag") or "").lower()
            input_type = str(item.get("type") or "").lower()
            role = str(item.get("role") or "").lower()
            if tag == "a":
                control_type = "Hyperlink"
            elif tag in {"button", "summary"} or role == "button":
                control_type = "Button"
            elif tag == "select" or role == "combobox":
                control_type = "ComboBox"
            elif tag == "textarea" or (tag == "input" and input_type not in {"checkbox", "radio", "button", "submit", "reset"}):
                control_type = "Edit"
            elif tag == "input" and input_type == "checkbox":
                control_type = "CheckBox"
            elif tag == "input" and input_type == "radio":
                control_type = "RadioButton"
            elif tag == "li" or role in {"listitem", "option"}:
                control_type = "ListItem"
            elif role in {"menuitem", "tab"}:
                control_type = "MenuItem" if role == "menuitem" else "TabItem"
            elif tag in text_tags:
                control_type = "Text"
            else:
                control_type = "Custom"
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "")
            node_id = f"cdp-n{idx + 1}"
            meta: dict[str, Any] = {
                "node_id": node_id,
                "window_id": browser_win.window_id if browser_win else 0,
                "window_name": browser_win.title if browser_win else str(snap.get("title") or "browser"),
                "hwnd": browser_win.hwnd if browser_win else 0,
                "name": name,
                "control_type": control_type,
                "class_name": f"dom:{tag}",
                "automation_id": f"dom-{idx + 1}",
                "rect": {"left": left, "top": top, "right": left + width, "bottom": top + height, "width": width, "height": height},
                "center": [left + width // 2, top + height // 2],
                "enabled": not bool(item.get("disabled")),
                "focused": bool(item.get("focused")),
                "focusable": True,
                "value": value or None,
                "source": "cdp",
                "tag": tag,
                "href": item.get("href") or "",
            }
            is_interactive = bool(tag in interactive_tags or role in {"button", "link", "checkbox", "radio", "tab", "menuitem", "combobox", "listitem", "option"})
            if is_interactive:
                elements.append(dict(meta))
                self.uia.elements[node_id] = {"element": None, "meta": dict(meta), "hwnd": meta["hwnd"]}
            if name:
                texts.append({"text": name, "window_id": meta["window_id"], "window_name": meta["window_name"], "node_id": node_id, "control_type": control_type})
            if value:
                texts.append({"text": value, "window_id": meta["window_id"], "window_name": meta["window_name"], "node_id": node_id, "control_type": control_type})
        body_text = str(snap.get("bodyText") or "")
        if body_text:
            texts.append({"text": body_text, "window_id": browser_win.window_id if browser_win else 0, "window_name": browser_win.title if browser_win else "", "node_id": "cdp-body", "control_type": "Document"})
        return {
            "windows": windows,
            "elements": elements,
            "scrollables": [],
            "texts": texts,
            "failed_windows": [],
            "nodes_visited": min(len(raw_elements), max_nodes),
            "truncated": len(raw_elements) > max_nodes,
            "timed_out": False,
            "source": "cdp",
            "cdp": {"url": snap.get("url"), "title": snap.get("title"), "geometry": geo},
        }

    def _dom_probe(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._cdp is None:
            raise WMISError("UNSUPPORTED_INTERACTION", "use_dom=True requires an attached browser CDP session.")
        condition = str(params.get("condition") or "")
        text = params.get("text")
        window_name = params.get("window_name")
        if condition == "active_window":
            windows = [w for w in self.registry.list_windows() if not w.minimized]
            if not windows:
                return {"matched": False, "detail": "no visible window in hidden desktop"}
            top = windows[0]
            if window_name and window_name.lower() not in top.title.lower():
                return {"matched": False, "detail": f"top window is '{top.title}'"}
            return {"matched": True, "detail": f"top window is '{top.title}'"}
        snap = self._cdp.dom_snapshot()
        needle = str(text or "").lower()
        wm_ok = not window_name or window_name.lower() in str(snap.get("title") or "").lower()
        if condition == "text_exists":
            if not text:
                raise ValueError("text is required for condition 'text_exists'")
            haystacks = [str(snap.get("bodyText") or ""), str(snap.get("title") or "")]
            for item in snap.get("elements") or []:
                haystacks.append(str(item.get("name") or ""))
                haystacks.append(str(item.get("value") or ""))
            if wm_ok and any(needle in h.lower() for h in haystacks):
                return {"matched": True, "detail": f"text '{text}' found in browser DOM"}
            return {"matched": False, "detail": f"text '{text}' not found in browser DOM"}
        elements = snap.get("elements") or []
        matched = []
        for item in elements:
            name = str(item.get("name") or "").lower()
            if text and needle not in name:
                continue
            matched.append(item)
        if condition == "element_exists":
            return {"matched": bool(matched), "detail": f"DOM element '{matched[0].get('name')}' found" if matched else "no matching DOM element found"}
        if condition == "element_enabled":
            enabled = [e for e in matched if not e.get("disabled")]
            return {"matched": bool(enabled), "detail": f"enabled DOM element '{enabled[0].get('name')}' found" if enabled else "matching DOM element is not enabled"}
        if condition == "focused_element":
            focused = [e for e in matched if e.get("focused")]
            if focused:
                return {"matched": True, "detail": f"focused DOM element '{focused[0].get('name')}'"}
            if text and text.lower() in str(snap.get("activeValue") or "").lower():
                return {"matched": True, "detail": "focused DOM input matches text"}
            return {"matched": False, "detail": "no focused DOM element found"}
        return {"matched": False, "detail": "condition was not evaluated"}

    def _app_control(self, params: dict[str, Any]) -> dict[str, Any]:
        mode = params.get("mode")
        window_id = params.get("window_id")
        hwnd = self.registry.resolve(int(window_id)) if window_id is not None else None
        if hwnd is None:
            # Fall back to last focused window for convenience.
            hwnd = self._last_focus_hwnd if self._last_focus_hwnd and api.is_window(self._last_focus_hwnd) else None
        if hwnd is None:
            raise ValueError("A valid window_id (or prior focus) is required for App control")
        if mode == "switch":
            # Restore if minimized, then raise/activate and remember as logical focus.
            if not api.activate_window(hwnd):
                raise ValueError("Failed to activate the hidden-desktop window")
            self._last_focus_hwnd = hwnd
            try:
                # Switching between two browser windows must also move the CDP target to
                # the newly active window's page.
                self._switch_cdp_to_active_window()
            except Exception:
                pass
            return {
                "ok": True,
                "hwnd": hwnd,
                "window_id": window_id,
                "mode": "switch",
                "minimized": api.is_iconic(hwnd),
                "rect": api.get_window_rect(hwnd).to_dict(),
            }
        if mode == "resize":
            window_loc = params.get("window_loc")
            window_size = params.get("window_size")
            rect = api.get_window_rect(hwnd)
            x, y = rect.left, rect.top
            width, height = rect.width(), rect.height()
            if window_loc is not None:
                if len(window_loc) != 2:
                    raise ValueError("window_loc must be [x, y]")
                x, y = int(window_loc[0]), int(window_loc[1])
            if window_size is not None:
                if len(window_size) != 2:
                    raise ValueError("window_size must be [width, height]")
                width, height = int(window_size[0]), int(window_size[1])
            if not api.move_window(hwnd, x, y, width, height):
                raise ValueError("MoveWindow failed")
            # The render pipeline re-captures the window on the next frame because its
            # geometry changed, so no explicit refresh is needed here.
            return {"ok": True, "hwnd": hwnd, "window_id": window_id, "rect": api.get_window_rect(hwnd).to_dict()}
        raise ValueError('mode must be "switch" or "resize"')


def _parse_size(raw: str) -> tuple[int, int]:
    low = raw.strip().lower()
    if low in {"none", "off", "0", ""}:
        return (0, 0)
    try:
        width, height = (int(part) for part in low.split("x"))
        return (width, height)
    except Exception:
        return (1920, 1080)


def _send_error(transport: PipeTransport, req_id: Any, exc: BaseException) -> None:
    if isinstance(exc, WMISError):
        error = exc.to_dict()
    elif isinstance(exc, ValueError):
        error = {"code": INVALID_ARGUMENT, "message": str(exc), "details": {}, "retryable": False, "hint": None}
    else:
        error = {
            "code": "WORKER_ERROR",
            "message": f"{type(exc).__name__}: {exc}",
            "details": {"traceback": traceback.format_exc(limit=4)},
            "retryable": False,
            "hint": None,
        }
    transport.send_json({"id": req_id, "ok": False, "error": error})


def run_worker(args: argparse.Namespace) -> int:
    log_dir = Path(args.runtime_dir).expanduser().resolve() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(log_dir / f"worker-{args.session_id}.log"),
        level=getattr(logging, os.environ.get("WMIS_LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    logger = logging.getLogger("wmis.worker")
    api.set_dpi_awareness()
    logger.info("worker starting read=%s write=%s desktop=%s", args.read_pipe, args.write_pipe, args.desktop_name)
    try:
        transport = connect_worker_pipes(args.read_pipe, args.write_pipe, timeout=10.0)
    except Exception as exc:
        logger.exception("worker failed to connect pipe")
        print(f"worker failed to connect pipe: {exc}", file=sys.stderr)
        return 2
    logger.info("connected pipe")

    frames: FrameChannelWriter | None = None
    frame_pipe = str(getattr(args, "frame_pipe", "") or "")
    if frame_pipe:
        try:
            frames = FrameChannelWriter(connect_pipe(frame_pipe, timeout=10.0))
            logger.info("frame channel connected: %s", frame_pipe)
        except Exception as exc:
            logger.warning("frame channel unavailable (%s); falling back to preview.capture RPC", exc)
            frames = None

    runtime: WorkerRuntime | None = None
    try:
        runtime = WorkerRuntime(args)
        logger.info("sending hello desktop=%s desktop_ok=%s", runtime.actual_desktop, runtime.desktop_matches())
        transport.send_json(runtime.hello())
        if not runtime.desktop_matches():
            logger.error("desktop mismatch; exiting")
            return 3
    except Exception as exc:
        try:
            transport.send_json({"type": "hello", "protocol": 1, "token": args.token, "error": f"{type(exc).__name__}: {exc}"})
        except Exception:
            pass
        return 4

    requests: queue.Queue[dict[str, Any] | None] = queue.Queue()
    preview_requests: queue.Queue[dict[str, Any] | None] = queue.Queue()
    preview_methods = {"preview.capture", "preview.start", "preview.stop"}

    def _reader() -> None:
        try:
            while True:
                kind, value = transport.recv_message()
                logger.debug("reader got kind=%s", kind)
                if kind == KIND_JSON:
                    method = value.get("method")
                    if method in preview_methods:
                        if method == "preview.capture" and preview_requests.qsize() >= 2:
                            # Preview capture backlog protection: drop oldest/new excess; controller uses stale fallback.
                            runtime.diag.inc("preview_requests_dropped")
                            continue
                        preview_requests.put(value)
                    else:
                        requests.put(value)
        except Exception as exc:
            logger.debug("reader loop ended: %s", exc)
        finally:
            requests.put(None)
            preview_requests.put(None)

    def _preview_loop() -> None:
        while True:
            message = preview_requests.get()
            if message is None:
                break
            req_id = message.get("id")
            method = message.get("method", "")
            params = message.get("params") or {}
            started = time.monotonic()
            try:
                result = runtime.handle_preview(method, params)
                if method == "preview.capture":
                    from windows_mcp_isolated.runtime.capture import CaptureResult

                    if isinstance(result, CaptureResult):
                        meta = result.meta()
                        meta["id"] = req_id
                        transport.send_binary(meta, result.png)
                    else:
                        transport.send_json({"id": req_id, "ok": True, "result": result})
                else:
                    transport.send_json({"id": req_id, "ok": True, "result": result})
                logger.debug(
                    "preview request done id=%s method=%s ms=%.1f",
                    req_id,
                    method,
                    (time.monotonic() - started) * 1000,
                )
            except Exception as exc:
                logger.exception("preview request failed id=%s method=%s", req_id, method)
                try:
                    _send_error(transport, req_id, exc)
                except Exception:
                    # The pipe is gone (controller stopped); keep the preview thread alive so a
                    # later session/respawn is not left without a preview consumer.
                    logger.warning("preview error response could not be sent: %s", exc)

    logger.info("starting worker preview capture thread")
    threading.Thread(target=_preview_loop, name="wm-isolated-worker-preview", daemon=True).start()

    stop_event = threading.Event()

    def _frame_push_loop() -> None:
        """Push preview frames on the dedicated channel while the preview is active."""
        from windows_mcp_isolated.runtime.capture import CaptureResult

        last_push_at = 0.0
        unchanged_interval = _unchanged_interval()
        while not stop_event.is_set():
            if frames is None or frames.is_closed:
                return
            if not runtime._preview_push_event.wait(0.1):
                continue
            if stop_event.is_set():
                return
            started = time.monotonic()
            try:
                result = runtime.preview_capture(
                    {
                        "max_image_size": list(runtime._preview_max_size),
                        "jpeg_quality": runtime._preview_quality,
                    }
                )
                if isinstance(result, CaptureResult) and result.png:
                    now = time.monotonic()
                    skip = (
                        unchanged_interval > 0
                        and bool(result.unchanged)
                        and (now - last_push_at) < unchanged_interval
                    )
                    if skip:
                        runtime.diag.inc("frames_push_skipped_unchanged")
                    else:
                        meta = result.meta()
                        meta["seq"] = int(runtime.diag.counter("preview_frames"))
                        meta["sent_at"] = time.time()
                        if not frames.send(meta, result.png):
                            runtime.diag.inc("frame_channel_failures")
                            logger.warning("frame channel write failed: %s", frames.last_error)
                            return
                        runtime.diag.inc("frames_pushed")
                        last_push_at = now
            except Exception as exc:
                runtime.diag.inc("frame_push_errors")
                logger.warning("frame push failed: %s", exc)
            interval = 1.0 / max(1.0, float(runtime._preview_fps))
            elapsed = time.monotonic() - started
            # Never busy-spin when a frame takes longer than the interval: the effective
            # rate simply drops to what the pipeline can sustain.
            stop_event.wait(max(0.0, interval - elapsed))

    if frames is not None:
        logger.info("starting worker frame push thread")
        threading.Thread(target=_frame_push_loop, name="wm-isolated-worker-frames", daemon=True).start()

    logger.info("hello sent; starting reader thread")
    threading.Thread(target=_reader, name="wm-isolated-worker-pipe", daemon=True).start()
    logger.info("reader thread started; initializing COM STA")
    # Initialize COM on the UI thread (STA).
    try:
        hr = api.ole32.CoInitializeEx(None, 0x2)
        logger.info("CoInitializeEx hr=%s", hr)
    except Exception:
        logger.exception("CoInitializeEx failed")

    try:
        while True:
            try:
                message = requests.get(timeout=0.25)
            except queue.Empty:
                try:
                    runtime._follow_active_cdp_target()
                except Exception:
                    pass
                continue
            if message is None:
                break
            if message.get("cancel"):
                continue
            req_id = message.get("id")
            method = message.get("method", "")
            params = message.get("params") or {}
            logger.info("request id=%s method=%s", req_id, method)
            if method == "session.shutdown":
                try:
                    transport.send_json({"id": req_id, "ok": True, "result": {"shutting_down": True}})
                except Exception:
                    pass
                preview_requests.put(None)
                stop_event.set()
                break
            try:
                result = runtime.handle(method, params)
                if method == "capture.compose":
                    from windows_mcp_isolated.runtime.capture import CaptureResult

                    if isinstance(result, CaptureResult):
                        meta = result.meta()
                        meta["id"] = req_id
                        transport.send_binary(meta, result.png)
                    else:
                        transport.send_json({"id": req_id, "ok": True, "result": result})
                else:
                    transport.send_json({"id": req_id, "ok": True, "result": result})
                logger.info("response sent id=%s method=%s", req_id, method)
            except Exception as exc:
                logger.exception("request failed id=%s method=%s", req_id, method)
                _send_error(transport, req_id, exc)
    finally:
        stop_event.set()
        if frames is not None:
            try:
                frames.close()
            except Exception:
                pass
        try:
            runtime._detach_cdp()
        except Exception:
            pass
        try:
            runtime.capture_service.shutdown()
        except Exception:
            pass
        try:
            api.ole32.CoUninitialize()
        except Exception:
            pass
        transport.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="windows_mcp_isolated.runtime.worker")
    parser.add_argument("--read-pipe", required=True)
    parser.add_argument("--write-pipe", required=True)
    parser.add_argument("--frame-pipe", default="")
    parser.add_argument("--token", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--desktop-name", required=True)
    parser.add_argument("--runtime-dir", required=True)
    args = parser.parse_args(argv)
    return run_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())
