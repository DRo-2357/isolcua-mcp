"""Unit tests for pipe framing/protocol helpers."""

from __future__ import annotations

import pytest

from windows_mcp_isolated.bridge import protocol


def test_json_frame_roundtrip() -> None:
    msg = {"id": 3, "method": "ping", "params": {"text": "中文🙂"}}
    frame = protocol.encode_json_frame(msg)
    length, kind = protocol.decode_header(frame[:5])
    assert kind == protocol.KIND_JSON
    assert length == len(frame) - 5
    decoded = protocol.decode_json_payload(frame[5:])
    assert decoded == msg


def test_binary_frame_roundtrip() -> None:
    meta = {"id": 9, "width": 4, "height": 2}
    data = b"\x89PNG\r\n\x1a\nfake"
    frame = protocol.encode_binary_frame(meta, data)
    length, kind = protocol.decode_header(frame[:5])
    assert kind == protocol.KIND_BINARY
    assert length == len(frame) - 5
    out_meta, out_data = protocol.decode_binary_payload(frame[5:])
    assert out_meta == meta
    assert out_data == data


def test_invalid_frames_rejected() -> None:
    with pytest.raises(protocol.ProtocolError):
        protocol.decode_header(b"123")
    with pytest.raises(protocol.ProtocolError):
        protocol.decode_json_payload(b"not-json")
    with pytest.raises(protocol.ProtocolError):
        protocol.decode_json_payload(b"[1,2,3]")
    with pytest.raises(protocol.ProtocolError):
        protocol.decode_binary_payload(b"\x00\x00")
    with pytest.raises(protocol.ProtocolError):
        protocol.encode_frame(99, b"x")


def test_json_frame_replaces_lone_surrogates() -> None:
    from windows_mcp_isolated.bridge.protocol import decode_header, decode_json_payload, encode_json_frame

    frame = encode_json_frame({"result": {"text": "bad\udf48name", "nested": ["ok", "x\ud800y"]}})
    length, kind = decode_header(frame[:5])
    decoded = decode_json_payload(frame[5:])
    assert decoded["result"]["text"].startswith("bad") and "\udf48" not in decoded["result"]["text"]
    assert "\ud800" not in decoded["result"]["nested"][1]
