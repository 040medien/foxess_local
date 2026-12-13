"""Wire framing and BLE command regression tests."""

from ipaddress import IPv4Address

import pytest

from custom_components.foxess_local.foxess_core import ble_protocol, protocol


def test_frame_buffer_preserves_split_marker_and_rejects_excess_length() -> None:
    raw = protocol.make_frame(b"\x7e\x7e", b"abcd", 1, b"payload", b"\xe7\xe7")
    buffer = bytearray(b"noise" + raw[:1])
    assert protocol.extract_frames(buffer) == []
    buffer.extend(raw[1:])
    assert [frame.raw for frame in protocol.extract_frames(buffer)] == [raw]
    oversized = protocol.make_frame(b"\x7e\x7e", b"abcd", 1, bytes(2292), b"\xe7\xe7")
    with pytest.raises(ValueError, match="too long"):
        protocol.parse_frame(oversized)
    assert protocol.extract_frames(bytearray(oversized)) == []


def test_endpoint_command_uses_function_first_layout() -> None:
    raw = ble_protocol.make_set_endpoint(b"abc", "192.0.2.3", 14431)
    expected = b"\x30\x3aabc\x00\x06" + IPv4Address("192.0.2.3").packed + b"\x38\x5f"
    assert raw == b"\x7f\x7f" + expected + protocol.crc16_le(expected) + b"\xf7\xf7"


@pytest.mark.parametrize(
    ("address", "port"), [("::1", 1), ("127.0.0.1", 0), ("127.0.0.1", 65536)]
)
def test_invalid_endpoint(address: str, port: int) -> None:
    with pytest.raises(ValueError):
        ble_protocol.make_set_endpoint(b"abc", address, port)
