"""Unit tests for gate state, snapshot label cache, and argument helpers."""

from __future__ import annotations

import pytest

from windows_mcp_isolated.compat.input_args import as_bool, as_int_list, as_loc, as_region
from windows_mcp_isolated.compat.wait_for import validate_wait_for_args
from windows_mcp_isolated.controller.gate import Gate
from windows_mcp_isolated.controller.snapshot_cache import SnapshotCache
from windows_mcp_isolated.errors import (
    ISOLATION_NOT_STARTED,
    ISOLATION_PAUSED,
    ISOLATION_STOPPED,
    LABEL_NOT_FOUND,
    WMISError,
)
from windows_mcp_isolated.models import SessionState


def test_gate_require_running() -> None:
    gate = Gate()
    with pytest.raises(WMISError) as info:
        gate.require_running()
    assert info.value.code == ISOLATION_NOT_STARTED
    gate.set(SessionState.RUNNING)
    gate.require_running()
    gate.set(SessionState.PAUSED)
    with pytest.raises(WMISError) as info:
        gate.require_running()
    assert info.value.code == ISOLATION_PAUSED
    gate.set(SessionState.STOPPED)
    with pytest.raises(WMISError) as info:
        gate.require_running()
    assert info.value.code == ISOLATION_STOPPED


def test_snapshot_cache_replace_and_resolve() -> None:
    cache = SnapshotCache()
    assert cache.epoch == 0
    epoch = cache.replace({1: {"x": 10, "y": 20, "node_id": "w1-n1"}})
    assert epoch == 1
    assert cache.resolve(1)["x"] == 10
    with pytest.raises(WMISError) as info:
        cache.resolve(2)
    assert info.value.code == LABEL_NOT_FOUND
    cache.replace({})
    with pytest.raises(WMISError) as info:
        cache.resolve(1)
    assert info.value.code == LABEL_NOT_FOUND


def test_input_args_and_wait_validation() -> None:
    assert as_bool("true", "x") is True
    assert as_bool("0", "x") is False
    with pytest.raises(ValueError):
        as_bool("maybe", "x")
    assert as_loc("[1, 2]") == [1, 2]
    assert as_int_list("[0,1]", "display") == [0, 1]
    assert as_region("[0,0,10,20]") == [0, 0, 10, 20]
    with pytest.raises(ValueError):
        as_loc([1])
    with pytest.raises(ValueError):
        as_region([0, 0, 10])
    assert validate_wait_for_args(condition="text_exists", text="OK", window_name=None, timeout=1, interval=0.1) == "text_exists"
    with pytest.raises(ValueError):
        validate_wait_for_args(condition="nope", text=None, window_name=None, timeout=1, interval=0.1)
    with pytest.raises(ValueError):
        validate_wait_for_args(condition="text_exists", text="", window_name=None, timeout=1, interval=0.1)
    with pytest.raises(ValueError):
        validate_wait_for_args(condition="element_exists", text=None, window_name=None, timeout=0, interval=0.1)
