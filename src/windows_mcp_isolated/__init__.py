"""Independent MCP server for a hidden AI-only Windows desktop.

This project borrows Windows-MCP-compatible tool semantics and selected
implementation ideas, but is a separate package that never modifies or
imports the installed ``windows-mcp`` distribution.
"""

__version__ = "0.1.0"

# The upstream version whose behavior and tool surface we currently mirror.
# See third_party/windows-mcp/UPSTREAM.md for provenance and update rules.
UPSTREAM_BASELINE = "windows-mcp 0.9.1"

__all__ = ["UPSTREAM_BASELINE", "__version__"]
