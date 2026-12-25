"""Skeleton/interface smoke tests."""

from __future__ import annotations

import asyncio

from fastmcp import Client

from windows_mcp_isolated import UPSTREAM_BASELINE, __version__
from windows_mcp_isolated.server import SERVER_NAME, build_server

EXPECTED_TOOLS = {
    "IsolationStatus",
    "IsolationControl",
    "Screenshot",
    "Snapshot",
    "Click",
    "Type",
    "Scroll",
    "Move",
    "Shortcut",
    "Wait",
    "WaitFor",
    "App",
    "DisplayInventory",
    "MultiSelect",
    "MultiEdit",
    "Clipboard",
    "ShareWindow",
    "VirtualDesktop",
}


def test_version_and_baseline() -> None:
    assert __version__ == "0.1.0"
    assert UPSTREAM_BASELINE == "windows-mcp 0.9.1"


def test_server_lists_tools_and_status_schema() -> None:
    async def scenario() -> None:
        async with Client(build_server()) as client:
            tools = await client.list_tools()
            names = {tool.name for tool in tools}
            assert names == EXPECTED_TOOLS
            result = await client.call_tool("IsolationStatus", {})
            data = result.structured_content
            assert data is not None
            assert data["server"] == SERVER_NAME
            assert data["upstream_baseline"] == UPSTREAM_BASELINE
            assert data["upstream_body_modified"] is False
            assert data["runtime_ready"] is True
            assert "state" in data
            assert "capabilities" in data
            assert "shared" in data and "virtual_desktop" in data

    asyncio.run(scenario())


def test_cli_version_and_help() -> None:
    from click.testing import CliRunner

    from windows_mcp_isolated.__main__ import main

    runner = CliRunner()
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"isolcua-mcp {__version__}"
    help_result = runner.invoke(main, ["--help"])
    assert help_result.exit_code == 0
    assert "serve" in help_result.output
    assert "doctor" in help_result.output
