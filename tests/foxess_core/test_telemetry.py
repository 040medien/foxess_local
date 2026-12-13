"""Decode the scaffold replay assets using the ported protocol."""

from pathlib import Path

import pytest

from custom_components.foxess_local.foxess_core import protocol, telemetry


@pytest.mark.parametrize(
    ("family", "model", "has_four_channels", "has_fault"),
    [("m1", "M1-800-E", False, True), ("q1", "Q1-2000-E", True, False)],
)
def test_decode_replay(family, model, has_four_channels, has_fault) -> None:
    path = Path(__file__).resolve().parents[1] / "fixtures" / f"{family}_telemetry.bin"
    frame = protocol.parse_frame(path.read_bytes())
    result = telemetry.decode_telemetry(frame.payload, model=model)
    assert frame.valid_crc
    assert result.include_pv34 is has_four_channels
    assert result.fault_active is has_fault
    assert result.pv1_power_w == 54
    assert result.pv2_power_w == 49
    assert result.generation_kwh == 10
    assert result.export_total_kwh == 5
    assert (result.pv3_power_w, result.pv4_power_w) == (
        (76, 39) if has_four_channels else (None, None)
    )
