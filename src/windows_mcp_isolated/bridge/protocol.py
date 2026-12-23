"""Length-prefixed framing for the controller <-> worker named pipe."""

from __future__ import annotations

import json
import struct
from typing import Any

KIND_JSON = 1
KIND_BINARY = 2


def _sanitize_surrogates(value: Any) -> Any:
    """Replace lone UTF-16 surrogates in strings so JSON/UTF-8 encoding never fails.

    UIA names/text occasionally contain unpaired surrogates from target applications;
    they are not valid Unicode scalar values and cannot be encoded as UTF-8.
    """
    if isinstance(value, str):
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            return value.encode("utf-8", "replace").decode("utf-8")
        return value
    if isinstance(value, dict):
        return {key: _sanitize_surrogates(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_surrogates(item) for item in value]
    return value

MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_BINARY_BYTES = 32 * 1024 * 1024


class ProtocolError(Exception):
    pass


def encode_frame(kind: int, payload: bytes) -> bytes:
    if kind not in (KIND_JSON, KIND_BINARY):
        raise ProtocolError(f"Unknown frame kind: {kind}")
    return struct.pack(">IB", len(payload), kind) + payload


def decode_header(header: bytes) -> tuple[int, int]:
    if len(header) != 5:
        raise ProtocolError("Short frame header")
    length, kind = struct.unpack(">IB", header)
    return length, kind


def encode_json_frame(message: dict[str, Any]) -> bytes:
    payload = json.dumps(_sanitize_surrogates(message), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_JSON_BYTES:
        raise ProtocolError(f"JSON frame too large: {len(payload)} bytes")
    return encode_frame(KIND_JSON, payload)


def decode_json_payload(payload: bytes) -> dict[str, Any]:
    if len(payload) > MAX_JSON_BYTES:
        raise ProtocolError(f"JSON frame too large: {len(payload)} bytes")
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"Invalid JSON frame: {exc}") from exc
    if not isinstance(value, dict):
        raise ProtocolError("JSON frame must be an object")
    return value


def encode_binary_frame(meta: dict[str, Any], data: bytes) -> bytes:
    meta_bytes = json.dumps(_sanitize_surrogates(meta), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    payload = struct.pack(">I", len(meta_bytes)) + meta_bytes + data
    if len(payload) > MAX_BINARY_BYTES:
        raise ProtocolError(f"Binary frame too large: {len(payload)} bytes")
    return encode_frame(KIND_BINARY, payload)


def decode_binary_payload(payload: bytes) -> tuple[dict[str, Any], bytes]:
    if len(payload) > MAX_BINARY_BYTES:
        raise ProtocolError(f"Binary frame too large: {len(payload)} bytes")
    if len(payload) < 4:
        raise ProtocolError("Short binary frame")
    meta_len = struct.unpack(">I", payload[:4])[0]
    if meta_len > len(payload) - 4:
        raise ProtocolError("Binary frame metadata length out of range")
    try:
        meta = json.loads(payload[4 : 4 + meta_len].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"Invalid binary frame metadata: {exc}") from exc
    if not isinstance(meta, dict):
        raise ProtocolError("Binary frame metadata must be an object")
    return meta, payload[4 + meta_len :]
