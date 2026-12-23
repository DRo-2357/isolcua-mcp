"""Minimal Chrome DevTools Protocol client for worker-launched browsers.

CDP is used for input (trusted mouse/keyboard events), DOM snapshots and
navigation only. Preview frames never come from CDP: every pixel of the monitor
picture is rendered from the window's own ``PrintWindow`` bitmap.

A background WebSocket reader thread keeps command responses flowing while a
separate writer thread serializes outgoing commands, so a slow send can never
stall the reader.
"""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from websockets.sync.client import connect as ws_connect

from windows_mcp_isolated.errors import CDP_UNAVAILABLE, WMISError


def _http_json(port: int, path: str, timeout: float = 5.0) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{port}{path}"
    try:
        with opener.open(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise WMISError(CDP_UNAVAILABLE, f"Could not query DevTools endpoint {url}: {exc}") from exc


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    error: WMISError | None = None


class CdpSession:
    def __init__(self, ws: Any, *, port: int, target: dict[str, Any]) -> None:
        self._ws = ws
        self.port = port
        self.target = target
        self._closed = False
        self._close_reason = "CDP connection is closed."
        self._send_lock = threading.RLock()
        self._pending_lock = threading.RLock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 0
        self._state_lock = threading.RLock()
        self.metrics: dict[str, Any] = {}
        self.geometry: dict[str, Any] = {}
        self._out_queue: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        self._writer = threading.Thread(target=self._write_loop, name="wm-isolated-cdp-writer", daemon=True)
        self._writer.start()
        self._reader = threading.Thread(target=self._read_loop, name="wm-isolated-cdp-reader", daemon=True)
        self._reader.start()

    @classmethod
    def attach(cls, port: int, timeout: float = 10.0, target_id: str | None = None) -> "CdpSession":
        targets = _http_json(port, "/json/list", timeout=timeout)
        pages = [
            item
            for item in targets
            if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl")
        ]
        if not pages:
            raise WMISError(CDP_UNAVAILABLE, f"No page target found on DevTools port {port}.")
        if target_id:
            page = next((item for item in pages if str(item.get("id") or "") == str(target_id)), None)
            if page is None:
                raise WMISError(CDP_UNAVAILABLE, f"Page target {target_id!r} was not found on DevTools port {port}.")
        else:
            page = next(
                (item for item in pages if not str(item.get("url", "")).startswith(("devtools://", "edge://", "chrome-extension://"))),
                pages[0],
            )
        try:
            ws = ws_connect(
                page["webSocketDebuggerUrl"],
                proxy=None,
                open_timeout=timeout,
                close_timeout=1.0,
                max_size=None,
                legacy=True,
            )
        except Exception as exc:
            raise WMISError(CDP_UNAVAILABLE, f"Failed to connect to page DevTools socket: {exc}") from exc
        session = cls(ws, port=port, target=page)
        try:
            session.send("Page.enable", timeout=timeout)
            session.send("Runtime.enable", timeout=timeout)
            try:
                session.send("Page.bringToFront", timeout=2.0)
            except WMISError:
                pass
            session.refresh_metrics()
        except Exception:
            session.close()
            raise
        return session

    # ------------------------------------------------------------------
    # Reader / command transport
    # ------------------------------------------------------------------
    def _read_loop(self) -> None:
        try:
            while True:
                with self._state_lock:
                    if self._closed:
                        return
                try:
                    raw = self._ws.recv()
                except Exception as exc:
                    self._mark_closed(f"CDP WebSocket closed: {exc}")
                    return
                if raw is None:
                    continue
                try:
                    message = json.loads(raw) if isinstance(raw, str) else json.loads(raw.decode("utf-8"))
                except Exception:
                    continue
                req_id = message.get("id")
                if req_id is not None:
                    with self._pending_lock:
                        pending = self._pending.pop(int(req_id), None)
                    if pending is None:
                        continue
                    if message.get("error"):
                        err = message.get("error") or {}
                        pending.error = WMISError(
                            CDP_UNAVAILABLE,
                            f"CDP error: {err.get('message') or err}",
                            details={"error": err},
                        )
                    else:
                        pending.result = message.get("result") or {}
                    pending.event.set()
                    continue
                # Events are not needed any more: the preview renders every pixel from
                # PrintWindow, so screencast frames are neither requested nor consumed.
        except Exception as exc:  # pragma: no cover - defensive
            self._mark_closed(f"CDP reader failed: {exc}")

    def _mark_closed(self, reason: str) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._close_reason = reason
            with self._pending_lock:
                pending = list(self._pending.values())
                self._pending.clear()
        for item in pending:
            item.error = WMISError(CDP_UNAVAILABLE, reason)
            item.event.set()

    def _write_loop(self) -> None:
        """Serialize all outgoing frames on a dedicated thread.

        The reader thread must never block on a WebSocket send, otherwise a
        slow/blocked send would stop command responses from being read and every
        subsequent CDP command would time out.
        """
        try:
            while True:
                message = self._out_queue.get()
                if message is None:
                    return
                with self._state_lock:
                    if self._closed:
                        return
                try:
                    self._ws.send(json.dumps(message))
                except Exception as exc:
                    self._mark_closed(f"CDP send failed: {exc}")
                    return
        except Exception as exc:  # pragma: no cover - defensive
            self._mark_closed(f"CDP writer failed: {exc}")

    def _enqueue(self, message: dict[str, Any]) -> None:
        with self._state_lock:
            closed = self._closed
            reason = self._close_reason
        if closed:
            raise WMISError(CDP_UNAVAILABLE, reason)
        self._out_queue.put(message)

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
        with self._send_lock:
            if self._closed:
                raise WMISError(CDP_UNAVAILABLE, self._close_reason)
            self._next_id += 1
            req_id = self._next_id
            pending = _Pending()
            with self._pending_lock:
                self._pending[req_id] = pending
            try:
                self._enqueue({"id": req_id, "method": method, "params": params or {}})
            except Exception:
                with self._pending_lock:
                    self._pending.pop(req_id, None)
                raise
        if not pending.event.wait(timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise WMISError(CDP_UNAVAILABLE, f"CDP command timed out ({method}).")
        if pending.error is not None:
            raise pending.error
        return pending.result or {}

    def evaluate(self, expression: str, *, await_promise: bool = False, timeout: float = 4.0) -> Any:
        result = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            text = result["exceptionDetails"].get("text") or "JavaScript evaluation failed"
            raise WMISError(CDP_UNAVAILABLE, f"CDP evaluation failed: {text}")
        remote = result.get("result") or {}
        return remote.get("value")

    # ------------------------------------------------------------------
    # Page geometry
    # ------------------------------------------------------------------
    def refresh_metrics(self, timeout: float = 4.0) -> dict[str, Any]:
        raw = self.evaluate(
            "JSON.stringify({url:location.href,title:document.title,innerWidth,innerHeight,"
            "outerWidth,outerHeight,screenX,screenY,devicePixelRatio,"
            "scrollWidth:document.documentElement.scrollWidth,scrollHeight:document.documentElement.scrollHeight})",
            timeout=timeout,
        )
        try:
            metrics = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except Exception as exc:
            raise WMISError(CDP_UNAVAILABLE, f"Invalid page metrics from CDP: {exc}") from exc
        dpr = float(metrics.get("devicePixelRatio") or 1.0)
        inner_w = float(metrics.get("innerWidth") or 0)
        inner_h = float(metrics.get("innerHeight") or 0)
        outer_h = float(metrics.get("outerHeight") or inner_h)
        screen_x = float(metrics.get("screenX") or 0)
        screen_y = float(metrics.get("screenY") or 0)
        origin_x = int(round(screen_x * dpr))
        origin_y = int(round((screen_y + max(0.0, outer_h - inner_h)) * dpr))
        width = int(round(inner_w * dpr))
        height = int(round(inner_h * dpr))
        geometry = {
            "origin_x": origin_x,
            "origin_y": origin_y,
            "width": width,
            "height": height,
            "dpr": dpr,
            "css_width": inner_w,
            "css_height": inner_h,
            "scroll_width": int(metrics.get("scrollWidth") or inner_w),
            "scroll_height": int(metrics.get("scrollHeight") or inner_h),
        }
        with self._state_lock:
            self.metrics = metrics
            self.geometry = geometry
        return geometry

    def screen_geometry(self, *, refresh: bool = True) -> dict[str, Any]:
        if refresh or not self.geometry:
            return self.refresh_metrics()
        with self._state_lock:
            return dict(self.geometry)

    def cached_geometry(self) -> dict[str, Any]:
        with self._state_lock:
            geo = dict(self.geometry)
            metrics = dict(self.metrics)
        if geo.get("width", 0) <= 0 or geo.get("height", 0) <= 0:
            try:
                geo = self.refresh_metrics()
            except WMISError:
                return {}
        return geo

    def contains_point(self, x: int, y: int) -> bool:
        if self._closed:
            return False
        try:
            geo = self.screen_geometry(refresh=True)
        except WMISError:
            return False
        return (
            geo["origin_x"] <= x < geo["origin_x"] + geo["width"]
            and geo["origin_y"] <= y < geo["origin_y"] + geo["height"]
        )

    def to_css_point(self, x: int, y: int) -> tuple[float, float]:
        geo = self.screen_geometry(refresh=True)
        dpr = geo["dpr"]
        return (x - geo["origin_x"]) / dpr, (y - geo["origin_y"]) / dpr

    # ------------------------------------------------------------------
    # Input
    # ------------------------------------------------------------------
    def dispatch_mouse(
        self,
        event_type: str,
        x: float,
        y: float,
        *,
        button: str = "left",
        buttons: int = 0,
        click_count: int = 1,
        modifiers: int = 0,
    ) -> None:
        params: dict[str, Any] = {
            "type": event_type,
            "x": float(x),
            "y": float(y),
            "buttons": int(buttons),
            "modifiers": int(modifiers),
        }
        if event_type != "mouseMoved":
            params["button"] = button
            params["clickCount"] = int(click_count)
        else:
            params["button"] = "none" if not buttons else button
        self.send("Input.dispatchMouseEvent", params, timeout=1.8)

    def click_css(self, x: float, y: float, *, button: str = "left", clicks: int = 1) -> None:
        button_name = {"left": "left", "right": "right", "middle": "middle"}[button]
        if clicks == 0:
            self.dispatch_mouse("mouseMoved", x, y, button="none", buttons=0)
            return
        buttons_mask = {"left": 1, "right": 2, "middle": 4}[button]
        for index in range(1, clicks + 1):
            self.dispatch_mouse("mouseMoved", x, y, button="none", buttons=0)
            self.dispatch_mouse("mousePressed", x, y, button=button_name, buttons=buttons_mask, click_count=index)
            time.sleep(0.02)
            self.dispatch_mouse("mouseReleased", x, y, button=button_name, buttons=0, click_count=index)
            time.sleep(0.03)

    def dispatch_key(
        self,
        key: str,
        code: str,
        vk: int,
        *,
        event_type: str = "keyDown",
        modifiers: int = 0,
        text: str | None = None,
    ) -> None:
        params: dict[str, Any] = {
            "type": event_type,
            "key": key,
            "code": code or key,
            "windowsVirtualKeyCode": int(vk),
            "nativeVirtualKeyCode": int(vk),
            "modifiers": int(modifiers),
        }
        if event_type == "keyDown" and text is not None:
            params["text"] = text
        self.send("Input.dispatchKeyEvent", params, timeout=1.8)

    def press_key(self, key: str, code: str, vk: int, *, modifiers: int = 0) -> None:
        self.dispatch_key(key, code, vk, event_type="keyDown", modifiers=modifiers)
        self.dispatch_key(key, code, vk, event_type="keyUp", modifiers=modifiers)

    def insert_text(self, text: str) -> None:
        self.send("Input.insertText", {"text": str(text)}, timeout=1.8)

    def type_at_css(
        self,
        x: float,
        y: float,
        text: str,
        *,
        clear: bool = False,
        caret_position: str = "idle",
        press_enter: bool = False,
    ) -> dict[str, Any]:
        self.click_css(x, y, button="left", clicks=1)
        time.sleep(0.05)
        if clear:
            self.press_key("a", "KeyA", 65, modifiers=2)
            self.press_key("Backspace", "Backspace", 8)
        elif caret_position == "start":
            self.press_key("Home", "Home", 36, modifiers=2)
        elif caret_position == "end":
            self.press_key("End", "End", 35, modifiers=2)
        if text:
            self.insert_text(text)
        if press_enter:
            self.press_key("Enter", "Enter", 13)
        time.sleep(0.06)
        readback = self.evaluate(
            "(() => { const e = document.activeElement; if (!e) return ''; "
            "if (typeof e.value === 'string') return e.value; "
            "return (e.innerText || e.textContent || ''); })()"
        )
        readback_text = "" if readback is None else str(readback)
        if text and text not in readback_text:
            body_text = self.evaluate("document.body ? document.body.innerText : ''") or ""
            if text not in str(body_text):
                raise WMISError(
                    "INPUT_NOT_VERIFIED",
                    f"CDP text input could not be verified (expected {text!r}, active element readback {readback_text!r}).",
                    details={"readback": readback_text},
                )
        if clear and text == "" and readback_text.strip():
            raise WMISError(
                "INPUT_NOT_VERIFIED",
                f"CDP clear could not be verified (active element readback {readback_text!r}).",
                details={"readback": readback_text},
            )
        return {"verified": "verified", "value": readback_text, "method": "cdp", "press_enter": press_enter, "note": ""}

    def scroll_at_css(self, x: float, y: float, delta_x: float, delta_y: float) -> None:
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": x, "y": y, "deltaX": delta_x, "deltaY": delta_y},
            timeout=1.8,
        )

    # ------------------------------------------------------------------
    # DOM snapshot
    # ------------------------------------------------------------------
    def dom_snapshot(self) -> dict[str, Any]:
        geo = self.screen_geometry(refresh=True)
        expression = r"""
        (() => {
          const sel = 'a,button,input,textarea,select,[role],h1,h2,h3,h4,p,li,label,summary,img[alt]';
          const out = [];
          const nodes = document.querySelectorAll(sel);
          for (let i = 0; i < nodes.length; i++) {
            const e = nodes[i];
            const r = e.getBoundingClientRect();
            const style = window.getComputedStyle(e);
            if (r.width <= 0 || r.height <= 0) continue;
            if (style.display === 'none' || style.visibility === 'hidden') continue;
            const tag = e.tagName.toLowerCase();
            const type = (e.getAttribute('type') || '').toLowerCase();
            let name = (e.getAttribute('aria-label') || '').trim();
            if (!name) name = (e.innerText || e.textContent || '').trim().slice(0, 120);
            if (!name && (tag === 'input' || tag === 'textarea')) name = (e.getAttribute('placeholder') || e.value || e.name || '').slice(0, 120);
            if (!name && tag === 'img') name = (e.getAttribute('alt') || '').slice(0, 120);
            const value = (typeof e.value === 'string') ? e.value : '';
            const disabled = !!e.disabled || e.getAttribute('aria-disabled') === 'true';
            const focused = document.activeElement === e;
            out.push({tag, type, role: e.getAttribute('role') || '', name, value, placeholder: e.getAttribute('placeholder') || '', disabled, focused, href: e.getAttribute('href') || '', rect: {x: r.x, y: r.y, w: r.width, h: r.height}});
          }
          const active = document.activeElement;
          return JSON.stringify({
            url: location.href,
            title: document.title,
            elements: out,
            bodyText: document.body ? document.body.innerText.slice(0, 4000) : '',
            activeTag: active ? active.tagName.toLowerCase() : '',
            activeValue: (active && typeof active.value === 'string') ? active.value : '',
            activeText: active ? (active.innerText || '').slice(0, 200) : ''
          });
        })()
        """
        raw = self.evaluate(expression)
        try:
            data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except Exception as exc:
            raise WMISError(CDP_UNAVAILABLE, f"Invalid DOM snapshot from CDP: {exc}") from exc
        data["geometry"] = geo
        return data

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._close_reason = "CDP connection is closed."
            with self._pending_lock:
                pending = list(self._pending.values())
                self._pending.clear()
        for item in pending:
            item.error = WMISError(CDP_UNAVAILABLE, self._close_reason)
            item.event.set()
        try:
            self._out_queue.put_nowait(None)
        except Exception:
            pass
        try:
            self._ws.close()
        except Exception:
            pass
        try:
            sock = getattr(self._ws, "socket", None)
            if sock is not None:
                sock.close()
        except Exception:
            pass
