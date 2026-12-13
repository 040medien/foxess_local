"""Check the replay assets independently of the protocol implementation."""

from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.mark.parametrize(("family", "pv_count"), [("m1", 2), ("q1", 4)])
def test_telemetry_replay_fixture(family: str, pv_count: int) -> None:
    frame = (FIXTURES / f"{family}_telemetry.bin").read_bytes()
    assert len(frame) == 251
    assert frame[:7] == bytes.fromhex("7e7e0200000000")
    assert int.from_bytes(frame[7:9], "big") == 238
    assert frame[-2:] == b"\xe7\xe7"
    assert int.from_bytes(frame[165:167], "big") == pv_count

    crc = 0xFFFF
    for byte in frame[2:-4]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    assert frame[-4:-2] == crc.to_bytes(2, "little")
