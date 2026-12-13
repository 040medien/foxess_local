"""Active Power Limit eligibility and injected transaction handling."""

import asyncio
from unittest.mock import Mock

import pytest

from custom_components.foxess_local.foxess_core import local_control, protocol


@pytest.mark.parametrize(
    ("model", "firmware", "supported"),
    [
        ("M1-800-E", "1.79", False),
        ("M1-800-E", "1.80", True),
        ("M1-800-E", "1.85", True),
        ("Q1-2000-E", "9.99", False),
    ],
)
def test_control_eligibility(model, firmware, supported) -> None:
    assert local_control.supports_active_power_limit(model, firmware) is supported


async def test_active_power_limit_echo() -> None:
    calls: asyncio.Queue[bytes] = asyncio.Queue()
    writer = Mock(spec=asyncio.StreamWriter)
    writer.is_closing.return_value = False
    writer.write.side_effect = calls.put_nowait
    control = local_control.LocalControl(writer)
    task = asyncio.create_task(control.write_active_power_limit(67))
    request = protocol.parse_frame(await asyncio.wait_for(calls.get(), timeout=1))
    assert request.device == b"\x12\x00\xf0\xaa"
    assert request.payload == b"\x01\x06\xca\x5a\x00\x43"
    response = protocol.parse_frame(
        protocol.make_frame(
            request.start,
            b"\x92" + request.device[1:],
            request.func,
            request.payload,
            request.end,
        )
    )
    assert control.is_our_frame(response)
    control.handle_response(response)
    assert await task is local_control.WriteResult.WRITE_CONFIRMED
