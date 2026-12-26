"""Pure helpers for Route 3 (VDD) posted input: mouse, keyboard, text, clipboard.

Nothing in this module touches the physical mouse/keyboard or the Windows system
clipboard.  The manager routes messages to allowed windows with posted messages;
these helpers only build message sequences, lParams and parsed shortcuts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from windows_mcp_isolated.errors import INVALID_ARGUMENT, WMISError

# ---------------------------------------------------------------------------
# Mouse
# ---------------------------------------------------------------------------
BUTTON_SPECS: dict[str, tuple[int, int, int, int]] = {
    "left": (0x0201, 0x0202, 0x0203, 0x0001),  # DOWN, UP, DBLCLK, MK_LBUTTON
    "right": (0x0204, 0x0205, 0x0206, 0x0002),
    "middle": (0x0207, 0x0208, 0x0209, 0x0010),
}
WM_MOUSEMOVE = 0x0200


def click_messages(button: str, clicks: int, lparam: int) -> list[tuple[int, int, int]]:
    """Build (message, wParam, lParam) button messages for a click count.

    ``clicks == 2`` is the standard Windows sequence
    ``DOWN -> UP -> DBLCLK -> UP`` (no duplicated second DOWN/UP).  Extra clicks
    repeat ``DBLCLK -> UP``.
    """
    if clicks <= 0:
        return []
    spec = BUTTON_SPECS.get(button)
    if spec is None:
        raise ValueError("button must be 'left', 'right' or 'middle'")
    down, up, dbl, mk = spec
    if clicks == 1:
        return [(down, mk, lparam), (up, 0, lparam)]
    messages: list[tuple[int, int, int]] = [(down, mk, lparam), (up, 0, lparam), (dbl, mk, lparam), (up, 0, lparam)]
    for _ in range(clicks - 2):
        messages.extend([(dbl, mk, lparam), (up, 0, lparam)])
    return messages


def interpolate_points(start: tuple[int, int], end: tuple[int, int], steps: int) -> list[tuple[int, int]]:
    """Return ``steps + 1`` linearly interpolated integer points including both ends."""
    count = max(1, int(steps))
    x0, y0 = int(start[0]), int(start[1])
    x1, y1 = int(end[0]), int(end[1])
    points: list[tuple[int, int]] = []
    for index in range(count + 1):
        if index == 0:
            points.append((x0, y0))
        elif index == count:
            points.append((x1, y1))
        else:
            t = index / float(count)
            points.append((int(round(x0 + (x1 - x0) * t)), int(round(y0 + (y1 - y0) * t))))
    return points


def drag_steps(start: tuple[int, int], end: tuple[int, int]) -> int:
    import math

    distance = math.hypot(int(end[0]) - int(start[0]), int(end[1]) - int(start[1]))
    return max(4, min(60, int(distance / 12)))


def drag_duration_ms(steps: int) -> float:
    return float(max(250, min(1200, int(steps) * 16)))


# ---------------------------------------------------------------------------
# Keyboard
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class KeySpec:
    name: str
    vk: int
    extended: bool = False
    char: str | None = None
    is_modifier: bool = False


def _build_key_specs() -> dict[str, KeySpec]:
    specs: dict[str, KeySpec] = {}

    def add(name: str, vk: int, *, extended: bool = False, char: str | None = None, modifier: bool = False, aliases: tuple[str, ...] = ()) -> None:
        spec = KeySpec(name, int(vk), extended, char, modifier)
        specs[name] = spec
        for alias in aliases:
            specs[alias] = spec

    for ch in "abcdefghijklmnopqrstuvwxyz":
        add(ch, ord(ch.upper()), char=ch)
    for ch in "0123456789":
        add(ch, ord(ch), char=ch)
    for index in range(1, 25):
        add(f"f{index}", 0x6F + index)
    add("enter", 0x0D, char="\r", aliases=("return",))
    add("esc", 0x1B, aliases=("escape",))
    add("tab", 0x09, char="\t")
    add("space", 0x20, char=" ")
    add("backspace", 0x08, aliases=("back",))
    add("delete", 0x2E, extended=True, aliases=("del",))
    add("insert", 0x2D, extended=True, aliases=("ins",))
    add("home", 0x24, extended=True)
    add("end", 0x23, extended=True)
    add("pageup", 0x21, extended=True, aliases=("prior", "pgup"))
    add("pagedown", 0x22, extended=True, aliases=("next", "pgdn"))
    add("up", 0x26, extended=True)
    add("down", 0x28, extended=True)
    add("left", 0x25, extended=True)
    add("right", 0x27, extended=True)
    add("shift", 0x10, modifier=True, aliases=("lshift",))
    specs["lshift"] = KeySpec("lshift", 0xA0, False, None, True)
    add("rshift", 0xA1, modifier=True)
    add("ctrl", 0x11, modifier=True, aliases=("control", "lctrl"))
    specs["lctrl"] = KeySpec("lctrl", 0xA2, False, None, True)
    add("rctrl", 0xA3, extended=True, modifier=True)
    add("alt", 0x12, modifier=True, aliases=("lalt",))
    specs["lalt"] = KeySpec("lalt", 0xA4, False, None, True)
    add("ralt", 0xA5, extended=True, modifier=True)
    add("win", 0x5B, extended=True, modifier=True, aliases=("lwin", "meta", "super"))
    add("rwin", 0x5C, extended=True, modifier=True)
    add("capslock", 0x14, aliases=("caps",))
    add("numlock", 0x90, extended=True)
    add("printscreen", 0x2C, extended=True, aliases=("prtsc", "snapshot"))
    add("pause", 0x13)
    add("apps", 0x5D, extended=True, aliases=("menu",))
    add("multiply", 0x6A)
    add("add", 0x6B)
    add("subtract", 0x6D)
    add("decimal", 0x6E)
    add("divide", 0x6F, extended=True)
    add("plus", 0xBB, char="+", aliases=("+",))
    add("minus", 0xBD, char="-", aliases=("-",))
    add("comma", 0xBC, char=",")
    add("period", 0xBE, char=".")
    add("slash", 0xBF, char="/")
    add("backtick", 0xC0, char="`")
    add("semicolon", 0xBA, char=";")
    add("quote", 0xDE, char="'")
    add("bracketleft", 0xDB, char="[")
    add("backslash", 0xDC, char="\\")
    add("bracketright", 0xDD, char="]")
    return specs


KEY_SPECS: dict[str, KeySpec] = _build_key_specs()

MODIFIER_NAMES = {"shift", "lshift", "rshift", "ctrl", "control", "lctrl", "rctrl", "alt", "lalt", "ralt", "win", "lwin", "rwin", "meta", "super"}
MODIFIER_ORDER = {"ctrl": 0, "control": 0, "lctrl": 0, "rctrl": 0, "alt": 1, "lalt": 1, "ralt": 1, "shift": 2, "lshift": 2, "rshift": 2, "win": 3, "lwin": 3, "rwin": 3, "meta": 3, "super": 3}


def key_spec(name: str) -> KeySpec:
    key = str(name or "").strip().lower()
    spec = KEY_SPECS.get(key)
    if spec is None:
        supported = ", ".join(sorted({spec.name for spec in KEY_SPECS.values()}))
        raise WMISError(
            INVALID_ARGUMENT,
            f"Unknown key or shortcut token {name!r}.",
            details={"supported_keys": supported},
        )
    return spec


@dataclass
class ShortcutSpec:
    modifiers: list[KeySpec] = field(default_factory=list)
    key: KeySpec = field(default_factory=lambda: KEY_SPECS["enter"])


def parse_shortcut(shortcut: str) -> ShortcutSpec:
    raw = str(shortcut or "").strip().lower()
    if not raw:
        raise WMISError(INVALID_ARGUMENT, "shortcut must not be empty.")
    if raw.endswith("++") and len(raw) > 2:
        tokens = raw[:-2].split("+") + ["+"]
    else:
        tokens = raw.split("+")
    if any(not token.strip() for token in tokens):
        raise WMISError(INVALID_ARGUMENT, f"Invalid shortcut {shortcut!r}: empty token.")
    tokens = [token.strip() for token in tokens]
    if len(tokens) == 1:
        return ShortcutSpec(modifiers=[], key=key_spec(tokens[0]))
    *leading, last = tokens
    modifiers: list[KeySpec] = []
    for token in leading:
        if token not in MODIFIER_NAMES:
            raise WMISError(
                INVALID_ARGUMENT,
                f"Invalid shortcut {shortcut!r}: only one non-modifier key is allowed; {token!r} is not a modifier.",
                hint="Use combinations like 'ctrl+shift+s' (modifiers first, one main key last).",
            )
        modifiers.append(key_spec(token))
    modifiers.sort(key=lambda item: MODIFIER_ORDER.get(item.name, 9))
    key = key_spec(last)
    return ShortcutSpec(modifiers=modifiers, key=key)


def key_lparam(vk: int, extended: bool = False, is_up: bool = False, repeat: int = 1) -> int:
    from windows_mcp_isolated.runtime import desktop_api as api

    scan = int(api.map_virtual_key(int(vk), 0)) & 0xFF
    count = max(1, int(repeat)) & 0xFFFF
    lparam = (count & 0xFFFF) | (scan << 16) | ((1 if extended else 0) << 24)
    if is_up:
        lparam = (lparam & 0x0FFFFFFF) | 0xC0000000
        lparam = (lparam & ~0xFFFF) | (1 if count else 0)
    return int(lparam) & 0xFFFFFFFF


def iter_utf16_units(text: str) -> list[int]:
    data = str(text).encode("utf-16-le", errors="surrogatepass")
    return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


def normalize_edit_text(text: str) -> str:
    return str(text).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r")


# ---------------------------------------------------------------------------
# Private clipboard (in-memory, never touches the Windows clipboard)
# ---------------------------------------------------------------------------
class VddPrivateClipboard:
    def __init__(self) -> None:
        self.text = ""

    def get(self) -> str:
        return self.text

    def set(self, text: str) -> None:
        self.text = str(text)

    def clear(self) -> None:
        self.text = ""


# ---------------------------------------------------------------------------
# Result helpers
# ---------------------------------------------------------------------------
POSTED_KEY_LIMITATIONS = [
    "posted key messages may be ignored by DirectInput/Raw Input/games/anti-cheat apps",
    "posted key messages do not update the target thread's async key state (GetKeyState); "
    "Ctrl/Shift/Alt shortcuts may be ignored or treated as plain keys by apps that check GetKeyState",
]
POSTED_MOUSE_LIMITATIONS = [
    "posted mouse messages are delivered asynchronously; verify with a fresh Snapshot",
]
WIN11_DESKTOP_POPUP_CLASS = "Microsoft.UI.Content.PopupWindowSiteBridge"
WIN11_DESKTOP_POPUP_LIMITATION = "win11_desktop_popup_posted_mouse_unsupported"
WIN11_DESKTOP_POPUP_NOTE = (
    "Windows 11 Explorer desktop popup menus (Microsoft.UI.Content.PopupWindowSiteBridge) cannot be "
    "driven with posted messages; try keyboard shortcuts (e.g. Shift+F10, subject to posted GetKeyState "
    "modifier limitations) or another tool instead. "
    "Browser/Edge right-click menus remain supported."
)
EXPLORER_FILE_DRAG_LIMITATION = "explorer_ole_file_drag_may_be_ignored"
EXPLORER_FILE_DRAG_NOTE = (
    "OLE file drag-and-drop in Explorer may not accept posted mouse messages; the generic posted drag "
    "sequence was still sent to the same top-level window. Use file cut/copy/paste shortcuts as an alternative."
)
