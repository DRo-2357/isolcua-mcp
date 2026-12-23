"""Browser launch profile persistence tests."""

from __future__ import annotations

from pathlib import Path

from windows_mcp_isolated.runtime.launch import _append_browser_args


def test_browser_uses_persistent_profile_across_sessions(tmp_path: Path) -> None:
    exe = Path("msedge.exe")
    args1, profile1 = _append_browser_args(
        exe, ["https://www.bing.com"], runtime_dir=tmp_path, session_id="s1", browser_cdp="auto"
    )
    args2, profile2 = _append_browser_args(
        exe, ["https://www.shmtu.edu.cn/"], runtime_dir=tmp_path, session_id="s2", browser_cdp="auto"
    )
    assert profile1 == profile2 == tmp_path / "profiles" / "persistent-msedge"
    assert profile1 is not None and profile1.is_dir()
    assert f"--user-data-dir={profile1}" in args1
    assert "--remote-debugging-port=0" in args1
    assert "--disable-sync" in args1
