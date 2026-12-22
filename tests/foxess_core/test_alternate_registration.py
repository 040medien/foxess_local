"""Regression coverage for the alternate startup registration (issue #4)."""

import asyncio
import ssl
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.foxess_local.foxess_core import protocol as p
from custom_components.foxess_local.foxess_core.server import (
    FoxessTlsServer,
    RelayConfig,
    Session,
)

SERIAL = "ABC123456789012"


def frame(payload, func=0x23):
    return p.parse_frame(
        p.make_frame(b"\x7e\x7e", b"\x01\x00\x00\x71", func, payload, b"\xe7\xe7")
    )


def registration(prefix):
    return frame(prefix + b"\x0f" + SERIAL.encode() + bytes(8))


PREFIXES = (b"\x01\x00\x01\x31", b"\x01\x00\x01\x30", b"\x01\x00\x02\x02")


@pytest.mark.parametrize("prefix", PREFIXES)
def test_startup_registration_variants(prefix):
    request = registration(prefix)
    assert p.startup_registration_serial(request) == SERIAL
    responder = p.BootstrapResponder()
    assert responder.response_for(request) == p.bootstrap_response(
        request, 0x81, 0x82, b"\x01\x01\x01\x00\x00"
    )
    assert responder.step == 1


def test_invalid_startup_registration():
    request = registration(b"\x01\x00\x02\x02")
    for invalid in (
        replace(request, valid_crc=False),
        frame(b"\x01\x00\x02\x02\x0f" + b"!" * 15 + bytes(8)),
        frame(bytes(28)),
    ):
        assert p.startup_registration_serial(invalid) is None
        responder = p.BootstrapResponder()
        assert responder.response_for(invalid) is None
        assert responder.step == 0


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("relay_enabled", [False, True])
async def test_registration_in_both_session_modes(prefix, relay_enabled):
    callbacks = Mock()
    server = FoxessTlsServer(callbacks, ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
    server.relay[SERIAL] = RelayConfig(enabled=relay_enabled)
    writer = Mock()
    writer.is_closing.return_value = False
    writer.drain = AsyncMock()
    writer.get_extra_info.return_value = ("127.0.0.1", 12345)
    session = Session(server, asyncio.StreamReader(), writer)
    upstream = Mock()
    upstream.is_closing.return_value = False
    upstream.transport.get_write_buffer_size.return_value = 0

    async def connect(config):
        return asyncio.StreamReader(), upstream

    session.connect_upstream = AsyncMock(side_effect=connect)
    request = registration(prefix)
    await session.handle_frame(request)
    assert server.sessions[SERIAL] is session
    if relay_enabled:
        session.connect_upstream.assert_awaited_once()
        upstream.write.assert_called_once_with(request.raw)
        writer.write.assert_not_called()
        assert session.bootstrap.step == 0
        session.close()
        writer.is_closing.return_value = True
        await session.downstream_task
    else:
        session.connect_upstream.assert_not_called()
        writer.write.assert_called_once()
        await session.handle_frame(frame(bytes(4)))
        await session.handle_frame(frame(bytes(1)))
        assert session.logged_in
        callbacks.on_login.assert_called_once_with(SERIAL, "127.0.0.1")
