"""MCP tool registration.

Tool modules are registered on a FastMCP instance in a single place so the
server assembly and the tests share the same catalog.
"""

from collections.abc import Callable
from typing import Any

from windows_mcp_isolated.tools import (
    app,
    clipboard,
    display,
    input,
    isolation,
    multi,
    share,
    snapshot,
    virtual_desktop,
)

_MODULES: tuple[Any, ...] = (
    isolation,
    snapshot,
    input,
    app,
    display,
    multi,
    clipboard,
    share,
    virtual_desktop,
)


def register_all(mcp: Any, **deps: Callable[..., Any]) -> None:
    """Register every tool module on *mcp*."""
    for module in _MODULES:
        module.register(mcp, **deps)


__all__ = ["register_all"]
