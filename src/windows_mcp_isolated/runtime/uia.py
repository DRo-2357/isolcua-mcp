"""UIAutomation service running on the worker's STA thread."""

from __future__ import annotations

import time
import traceback
from typing import Any

from windows_mcp_isolated.errors import (
    UIA_UNAVAILABLE,
    UNSUPPORTED_INTERACTION,
    WMISError,
)
from windows_mcp_isolated.runtime.windows import WindowRegistry

CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

INTERACTIVE_TYPES = {
    "Button",
    "CheckBox",
    "ComboBox",
    "Edit",
    "Hyperlink",
    "ListItem",
    "MenuItem",
    "RadioButton",
    "Slider",
    "Spinner",
    "TabItem",
    "TreeItem",
    "DataItem",
    "SplitButton",
    "ScrollBar",
}

SCROLLABLE_TYPES = {
    "Pane",
    "List",
    "Document",
    "Tree",
    "DataGrid",
    "Table",
    "Edit",
    "Text",
    "Group",
}

PROBE_CONDITIONS = {
    "text_exists",
    "active_window",
    "element_exists",
    "element_enabled",
    "focused_element",
}


def _rect_to_dict(rect: Any) -> dict[str, int] | None:
    if rect is None:
        return None
    try:
        if isinstance(rect, (tuple, list)):
            left, top, right, bottom = (int(v) for v in rect)
        else:
            left = int(rect.left)
            top = int(rect.top)
            right = int(rect.right)
            bottom = int(rect.bottom)
    except Exception:
        return None
    width = max(0, right - left)
    height = max(0, bottom - top)
    return {
        "left": left,
        "top": top,
        "right": right,
        "bottom": bottom,
        "width": width,
        "height": height,
    }


class UiaService:
    def __init__(self) -> None:
        self._mod: Any = None
        self._auto: Any = None
        self._init_error: str | None = None
        self.elements: dict[str, dict[str, Any]] = {}

    @property
    def mod(self) -> Any:
        return self._mod

    def _ensure(self) -> Any:
        if self._auto is not None:
            return self._auto
        if self._init_error is not None:
            raise WMISError(UIA_UNAVAILABLE, self._init_error)
        try:
            import comtypes
            import comtypes.client

            self._comtypes = comtypes
            module = comtypes.client.GetModule("UIAutomationCore.dll")
            self._mod = module
            try:
                auto = comtypes.client.CreateObject(module.CUIAutomation8, interface=module.IUIAutomation2)
                try:
                    auto.ConnectionTimeout = 2500
                    auto.TransactionTimeout = 10000
                except Exception:
                    pass
            except Exception:
                auto = comtypes.client.CreateObject(
                    "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                    interface=module.IUIAutomation,
                )
            self._auto = auto
            return auto
        except Exception as exc:
            self._init_error = f"Failed to initialize UIAutomation: {exc}"
            raise WMISError(UIA_UNAVAILABLE, self._init_error) from exc

    # ------------------------------------------------------------------
    # Element helpers
    # ------------------------------------------------------------------
    def _safe_attr(self, element: Any, name: str, default: Any = None) -> Any:
        try:
            return getattr(element, name)
        except Exception:
            return default

    def element_from_handle(self, hwnd: int) -> Any | None:
        try:
            auto = self._ensure()
            return auto.ElementFromHandle(hwnd)
        except WMISError:
            raise
        except Exception:
            return None

    def element_from_point(self, x: int, y: int) -> Any | None:
        try:
            auto = self._ensure()
            mod = self._mod
            point = mod.tagPOINT(int(x), int(y))
            return auto.ElementFromPoint(point)
        except WMISError:
            raise
        except Exception:
            return None

    def get_pattern(self, element: Any, pattern_id_const: str, interface_name: str) -> Any | None:
        try:
            auto = self._ensure()
            mod = self._mod
            pattern_id = getattr(mod, pattern_id_const)
            pattern = element.GetCurrentPattern(pattern_id)
            if not pattern:
                return None
            interface = getattr(mod, interface_name)
            return pattern.QueryInterface(interface)
        except Exception:
            return None

    def get_value_pattern(self, element: Any) -> Any | None:
        return self.get_pattern(element, "UIA_ValuePatternId", "IUIAutomationValuePattern")

    def get_value(self, element: Any) -> str | None:
        pat = self.get_value_pattern(element)
        if pat is None:
            return None
        try:
            value = pat.CurrentValue
            return str(value) if value is not None else ""
        except Exception:
            return None

    def set_value(self, element: Any, text: str) -> bool:
        pat = self.get_value_pattern(element)
        if pat is None:
            return False
        try:
            if bool(pat.CurrentIsReadOnly):
                return False
            hr = pat.SetValue(str(text))
            return hr == 0
        except Exception:
            return False

    def control_type_id(self, element: Any) -> int | None:
        value = self._safe_attr(element, "CurrentControlType")
        try:
            return int(value) if value is not None else None
        except Exception:
            return None

    def try_focus(self, element: Any) -> bool:
        try:
            element.SetFocus()
            return True
        except Exception:
            return False

    def try_invoke(self, element: Any) -> bool:
        pat = self.get_pattern(element, "UIA_InvokePatternId", "IUIAutomationInvokePattern")
        if pat is None:
            return False
        try:
            return pat.Invoke() == 0
        except Exception:
            return False

    def try_select_item(self, element: Any) -> bool:
        pat = self.get_pattern(element, "UIA_SelectionItemPatternId", "IUIAutomationSelectionItemPattern")
        if pat is None:
            return False
        try:
            return pat.Select() == 0
        except Exception:
            return False

    def try_toggle(self, element: Any) -> bool:
        pat = self.get_pattern(element, "UIA_TogglePatternId", "IUIAutomationTogglePattern")
        if pat is None:
            return False
        try:
            return pat.Toggle() == 0
        except Exception:
            return False

    def try_expand_collapse(self, element: Any) -> bool:
        pat = self.get_pattern(element, "UIA_ExpandCollapsePatternId", "IUIAutomationExpandCollapsePattern")
        if pat is None:
            return False
        try:
            state = int(pat.CurrentExpandCollapseState)
            # ExpandCollapseState_Expanded == 1; Expanded/PartiallyExpanded == 1/2
            if state in (1, 2):
                return pat.Collapse() == 0
            return pat.Expand() == 0
        except Exception:
            return False

    def get_scroll_pattern(self, element: Any) -> Any | None:
        return self.get_pattern(element, "UIA_ScrollPatternId", "IUIAutomationScrollPattern")

    def selected_tab_name(self, hwnd: int, *, timeout: float = 0.8) -> str | None:
        """Return the selected TabItem name of a browser window (active tab), if available."""
        try:
            auto = self._ensure()
            mod = self._mod
            root = auto.ElementFromHandle(hwnd)
            if root is None:
                return None
            true_condition = auto.CreateTrueCondition()
            stack: list[tuple[Any, int]] = [(root, 0)]
            visited = 0
            deadline = time.monotonic() + max(0.1, timeout)
            while stack and visited < 800 and time.monotonic() < deadline:
                element, depth = stack.pop()
                visited += 1
                try:
                    control_type_id = int(self._safe_attr(element, "CurrentControlType", 0) or 0)
                    if control_type_id == 50019:  # TabItem
                        pat = self.get_pattern(element, "UIA_SelectionItemPatternId", "IUIAutomationSelectionItemPattern")
                        if pat is not None:
                            try:
                                if bool(pat.CurrentIsSelected):
                                    name = str(self._safe_attr(element, "CurrentName", "") or "").strip()
                                    if name:
                                        return name[:200]
                            except Exception:
                                pass
                    if depth < 12:
                        children = element.FindAll(mod.TreeScope_Children, true_condition)
                        if children is not None and children.Length <= 400:
                            for index in range(children.Length - 1, -1, -1):
                                child = children.GetElement(index)
                                if child is not None:
                                    stack.append((child, depth + 1))
                except Exception:
                    continue
        except Exception:
            return None
        return None

    # ------------------------------------------------------------------
    # Snapshot traversal
    # ------------------------------------------------------------------
    def snapshot(
        self,
        registry: WindowRegistry,
        *,
        window_ids: list[int] | None = None,
        include_tree: bool = True,
        max_nodes: int = 600,
        timeout_ms: int | None = None,
        use_dom: bool = False,
        debug: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        if use_dom:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "use_dom=True requires browser CDP support, which is unavailable for this target.",
            )
        auto = self._ensure()
        mod = self._mod
        true_condition = auto.CreateTrueCondition()
        windows = registry.list_windows()
        if window_ids is not None:
            wanted = {int(w) for w in window_ids}
            windows = [w for w in windows if w.window_id in wanted]
        self.elements = {}
        interactive: list[dict[str, Any]] = []
        scrollables: list[dict[str, Any]] = []
        texts: list[dict[str, Any]] = []
        failed_windows: list[dict[str, Any]] = []
        nodes_visited = 0
        node_counter = 0
        timed_out = False
        truncated = False
        debug_nodes: list[dict[str, Any]] = []
        deadline = time.monotonic() + (timeout_ms / 1000.0 if timeout_ms else 25.0)
        max_nodes = max(50, min(3000, int(max_nodes)))

        def _name_matches(value: Any, expected: str) -> bool:
            return expected.lower() in str(value or "").lower()

        for window in windows:
            if window.minimized:
                continue
            if time.monotonic() >= deadline:
                timed_out = True
                break
            try:
                root = auto.ElementFromHandle(window.hwnd)
            except Exception as exc:
                failed_windows.append({"window_id": window.window_id, "hwnd": window.hwnd, "reason": str(exc)})
                continue
            if root is None:
                failed_windows.append({"window_id": window.window_id, "hwnd": window.hwnd, "reason": "ElementFromHandle returned null"})
                continue

            stack: list[tuple[Any, int]] = [(root, 0)]
            first = True
            while stack:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                if nodes_visited >= max_nodes:
                    truncated = True
                    break
                element, depth = stack.pop()
                nodes_visited += 1
                is_root = first
                first = False
                if depth > 12:
                    continue
                try:
                    offscreen = bool(self._safe_attr(element, "CurrentIsOffscreen", False))
                    control_type_id = int(self._safe_attr(element, "CurrentControlType", 0) or 0)
                    control_type = CONTROL_TYPE_NAMES.get(control_type_id, f"Control{control_type_id}")
                    name = str(self._safe_attr(element, "CurrentName", "") or "")
                    class_name = str(self._safe_attr(element, "CurrentClassName", "") or "")
                    automation_id = str(self._safe_attr(element, "CurrentAutomationId", "") or "")
                    enabled = bool(self._safe_attr(element, "CurrentIsEnabled", False))
                    focused = bool(self._safe_attr(element, "CurrentHasKeyboardFocus", False))
                    focusable = bool(self._safe_attr(element, "CurrentIsKeyboardFocusable", False))
                    rect = _rect_to_dict(self._safe_attr(element, "CurrentBoundingRectangle", None))
                    value = self.get_value(element) if control_type in {"Edit", "ComboBox", "Document", "Spinner"} else None
                except Exception:
                    # Stale/dead branch; try siblings via parent walker is not tracked, just skip.
                    continue

                if debug:
                    debug_nodes.append(
                        {
                            "window_id": window.window_id,
                            "depth": depth,
                            "is_root": is_root,
                            "control_type": control_type,
                            "name": name,
                            "class_name": class_name,
                            "offscreen": offscreen,
                            "focusable": focusable,
                            "rect": rect,
                        }
                    )
                if not is_root and rect and not offscreen and rect["width"] > 0 and rect["height"] > 0:
                    node_counter += 1
                    node_id = f"w{window.window_id}-n{node_counter}"
                    meta: dict[str, Any] = {
                        "node_id": node_id,
                        "window_id": window.window_id,
                        "window_name": window.title,
                        "hwnd": window.hwnd,
                        "name": name,
                        "control_type": control_type,
                        "class_name": class_name,
                        "automation_id": automation_id,
                        "rect": rect,
                        "center": [rect["left"] + rect["width"] // 2, rect["top"] + rect["height"] // 2],
                        "enabled": enabled,
                        "focused": focused,
                        "focusable": focusable,
                        "value": value,
                    }
                    # Try scroll pattern for potentially scrollable controls.
                    scroll_info = None
                    if control_type in SCROLLABLE_TYPES:
                        sp = self.get_scroll_pattern(element)
                        if sp is not None:
                            try:
                                v_scroll = bool(sp.CurrentVerticallyScrollable)
                                h_scroll = bool(sp.CurrentHorizontallyScrollable)
                                if v_scroll or h_scroll:
                                    scroll_info = {
                                        "vertical": v_scroll,
                                        "horizontal": h_scroll,
                                        "vertical_percent": None if not v_scroll else float(sp.CurrentVerticalScrollPercent),
                                        "horizontal_percent": None if not h_scroll else float(sp.CurrentHorizontalScrollPercent),
                                    }
                            except Exception:
                                scroll_info = None
                    if scroll_info:
                        meta["scrollable"] = scroll_info
                        scrollables.append(dict(meta))
                        self.elements[node_id] = {"element": element, "meta": dict(meta), "hwnd": window.hwnd}
                    if control_type in INTERACTIVE_TYPES or focusable:
                        if not offscreen:
                            interactive.append(dict(meta))
                            if scroll_info is None or node_id not in self.elements:
                                self.elements[node_id] = {"element": element, "meta": dict(meta), "hwnd": window.hwnd}
                    if control_type == "Text" or (name and control_type in {"Document", "Edit"}):
                        if name:
                            texts.append(
                                {
                                    "text": name,
                                    "window_id": window.window_id,
                                    "window_name": window.title,
                                    "node_id": node_id,
                                    "control_type": control_type,
                                }
                            )
                    if value:
                        texts.append(
                            {
                                "text": value,
                                "window_id": window.window_id,
                                "window_name": window.title,
                                "node_id": node_id,
                                "control_type": control_type,
                            }
                        )
                    if focused:
                        # Make sure focused elements are reachable for WaitFor(focused_element).
                        self.elements.setdefault(node_id, {"element": element, "meta": dict(meta), "hwnd": window.hwnd})

                if include_tree and depth < 12:
                    try:
                        child_collection = element.FindAll(mod.TreeScope_Children, true_condition)
                        if child_collection is not None:
                            for index in range(child_collection.Length - 1, -1, -1):
                                child = child_collection.GetElement(index)
                                if child is not None:
                                    stack.append((child, depth + 1))
                    except Exception as exc:
                        if debug:
                            debug_nodes.append(
                                {"window_id": window.window_id, "children_error": f"{type(exc).__name__}: {exc}"}
                            )
                if nodes_visited >= max_nodes:
                    truncated = True
                    break
            if timed_out or truncated:
                break

        return {
            "windows": [w.to_dict() for w in windows],
            "elements": interactive,
            "scrollables": scrollables,
            "texts": texts,
            "failed_windows": failed_windows,
            "nodes_visited": nodes_visited,
            "truncated": truncated,
            "timed_out": timed_out,
            **({"debug_nodes": debug_nodes} if debug else {}),
        }

    # ------------------------------------------------------------------
    # WaitFor probe
    # ------------------------------------------------------------------
    def probe(
        self,
        registry: WindowRegistry,
        *,
        condition: str,
        text: str | None = None,
        window_name: str | None = None,
        use_dom: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        if condition not in PROBE_CONDITIONS:
            raise ValueError(
                f"Unknown WaitFor condition '{condition}'. Valid: {', '.join(sorted(PROBE_CONDITIONS))}"
            )
        if use_dom:
            raise WMISError(
                UNSUPPORTED_INTERACTION,
                "use_dom=True requires browser CDP support, which is unavailable for this target.",
            )
        if condition == "active_window":
            windows = registry.list_windows()
            active = [w for w in windows if not w.minimized]
            if not active:
                return {"matched": False, "detail": "no visible window in hidden desktop"}
            top = active[0]
            if window_name and window_name.lower() not in top.title.lower():
                return {"matched": False, "detail": f"top window is '{top.title}'"}
            return {"matched": True, "detail": f"top window is '{top.title}' (class={top.class_name})"}

        state = self.snapshot(registry, include_tree=True, max_nodes=500, timeout_ms=6000)
        elements = state["elements"]
        texts = state["texts"]
        windows = state["windows"]

        def _wm(win_title: str) -> bool:
            return not window_name or window_name.lower() in str(win_title or "").lower()

        if condition == "text_exists":
            if not text:
                raise ValueError("text is required for condition 'text_exists'")
            needle = text.lower()
            for item in texts:
                if needle in str(item.get("text", "")).lower() and _wm(item.get("window_name", "")):
                    return {"matched": True, "detail": f"text '{text}' found"}
            for win in windows:
                if _wm(win.get("title", "")) and needle in str(win.get("title", "")).lower():
                    return {"matched": True, "detail": f"text '{text}' found in window title"}
            return {"matched": False, "detail": f"text '{text}' not found"}

        def _matching_elements() -> list[dict[str, Any]]:
            result = []
            for element in elements:
                if not _wm(element.get("window_name", "")):
                    continue
                if text and text.lower() not in str(element.get("name", "")).lower():
                    continue
                result.append(element)
            return result

        if condition == "element_exists":
            matched = _matching_elements()
            if matched:
                return {"matched": True, "detail": f"element '{matched[0].get('name') or matched[0].get('control_type')}' found"}
            return {"matched": False, "detail": "no matching element found"}
        if condition == "element_enabled":
            matched = [e for e in _matching_elements() if e.get("enabled")]
            if matched:
                return {"matched": True, "detail": f"enabled element '{matched[0].get('name') or matched[0].get('control_type')}' found"}
            return {"matched": False, "detail": "matching element is not enabled"}
        if condition == "focused_element":
            for element in elements:
                if element.get("focused") and _wm(element.get("window_name", "")):
                    if text and text.lower() not in str(element.get("name", "")).lower():
                        continue
                    return {"matched": True, "detail": f"focused element '{element.get('name') or element.get('control_type')}'"}
            return {"matched": False, "detail": "no focused element found"}
        return {"matched": False, "detail": "condition was not evaluated"}
