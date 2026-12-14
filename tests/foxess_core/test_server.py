"""Exercise the shared TLS server with simulated logger connections."""

import asyncio
import ssl
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

from custom_components.foxess_local.foxess_core import cert, protocol
from custom_components.foxess_local.foxess_core import server as server_module
from custom_components.foxess_local.foxess_core.local_control import WriteResult
from custom_components.foxess_local.foxess_core.server import (
    FoxessTlsServer,
    RelayConfig,
)


def _frame(payload: bytes, device: bytes = b"\x2a\x01\x02\x03") -> bytes:
    return protocol.make_frame(b"\x7e\x7e", device, 0x8F, payload, b"\xe7\xe7")


async def _read_frame(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readexactly(9)
    return header + await reader.readexactly(int.from_bytes(header[7:9], "big") + 4)


@asynccontextmanager
async def _logger(port: int, serial: str):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=context)
    try:
        registration = b"\x01\x00\x01\x31\x0f" + serial.encode() + b"\x05v1.31\x00\x00"
        async with asyncio.timeout(3):
            for payload in (registration, b"\0" * 4, b"\0"):
                writer.write(_frame(payload))
                await writer.drain()
                assert protocol.parse_frame(await _read_frame(reader)).valid_crc
        yield reader, writer
    finally:
        writer.close()
        await asyncio.gather(writer.wait_closed(), return_exceptions=True)


async def test_two_loggers_replacement_and_mesh_telemetry() -> None:
    parent, child = "60MLAB000000001", "60MLAB000000002"
    callbacks = Mock()
    received = asyncio.Event()
    callbacks.on_telemetry.side_effect = lambda *_: received.set()
    server = FoxessTlsServer(
        callbacks, cert.build_server_ssl_context(*cert.generate_self_signed_cert_pem())
    )
    await server.start("127.0.0.1", 0)
    try:
        port = server.listener.sockets[0].getsockname()[1]
        async with (
            _logger(port, parent) as (old_reader, _),
            _logger(port, child) as (_, follower),
        ):
            role = b"\x01\x05\x01\x02\x0f" + parent.encode()
            follower.write(
                protocol.make_frame(b"\x7f\x7f", b"abcd", 1, role, b"\xf7\xf7")
            )
            replay = (
                Path(__file__).resolve().parents[1] / "fixtures" / "m1_telemetry.bin"
            )
            valid = replay.read_bytes()
            follower.write(valid[:-3] + bytes([valid[-3] ^ 1]) + valid[-2:] + valid)
            await follower.drain()
            await asyncio.wait_for(received.wait(), 2)
            assert callbacks.on_telemetry.call_count == 1
            callbacks.on_mesh_role.assert_called_once_with(child, "follower", parent)
            assert callbacks.on_telemetry.call_args.args[0] == child
            old_session = server.sessions[parent]
            async with _logger(port, parent):
                assert server.sessions[parent] is not old_session
                assert await asyncio.wait_for(old_reader.read(1), 2) == b""
                callbacks.on_disconnect.assert_not_called()
    finally:
        await server.stop()


async def test_pending_power_limit_retries_on_reconnect() -> None:
    callbacks = Mock()
    command_applied = asyncio.Event()
    callbacks.on_power_limit.side_effect = lambda *_: command_applied.set()
    server = FoxessTlsServer(
        callbacks, cert.build_server_ssl_context(*cert.generate_self_signed_cert_pem())
    )
    await server.start("127.0.0.1", 0)
    serial = "60MLAB000000001"
    port = server.listener.sockets[0].getsockname()[1]
    server.configure(serial, RelayConfig(), control_enabled=True)
    try:
        assert (
            await server.async_set_active_power_limit(serial, 42)
            == WriteResult.WRITE_NO_CONNECTION
        )
        async with _logger(port, serial) as (reader, writer):
            product = bytearray(108)
            product[42:50] = b"M1-800-E"
            product[76:80] = b"1.80"
            writer.write(
                protocol.make_frame(
                    b"\x7e\x7e", b"\x01\0\0\0", 0, bytes(product), b"\xe7\xe7"
                )
            )
            await writer.drain()
            frame = protocol.parse_frame(await asyncio.wait_for(_read_frame(reader), 2))
            assert frame.payload == b"\x01\x06\xca\x5a\x00\x2a"
            writer.write(
                protocol.make_frame(
                    frame.start,
                    b"\x92" + frame.device[1:],
                    frame.func,
                    frame.payload,
                    frame.end,
                )
            )
            await writer.drain()
            await asyncio.wait_for(command_applied.wait(), 2)
            callbacks.on_power_limit.assert_called_once_with(serial, 42)
            assert server.pending_active_power_limit(serial) is None
    finally:
        await server.stop()


async def test_relay_rejects_unpinned_peer_before_forwarding() -> None:
    seen = asyncio.get_running_loop().create_future()
    pem = cert.generate_self_signed_cert_pem()
    context = cert.build_server_ssl_context(*pem)

    async def upstream(reader, writer):
        try:
            seen.set_result(await reader.read())
        finally:
            writer.close()
            await writer.wait_closed()

    upstream_listener = await asyncio.start_server(
        upstream, "127.0.0.1", 0, ssl=context
    )
    server = FoxessTlsServer(Mock(), context)
    await server.start("127.0.0.1", 0)
    serial = "60MLAB000000001"
    port = server.listener.sockets[0].getsockname()[1]
    upstream_port = upstream_listener.sockets[0].getsockname()[1]
    server.configure(
        serial,
        RelayConfig(True, "127.0.0.1", upstream_port, "0" * 64),
        control_enabled=False,
    )
    context_client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context_client.check_hostname = False
    context_client.verify_mode = ssl.CERT_NONE
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", port, ssl=context_client
        )
        try:
            writer.write(
                _frame(b"\x01\x00\x01\x31\x0f" + serial.encode() + b"\x05v1.31\x00\x00")
            )
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 2) == b""
            assert await asyncio.wait_for(seen, 2) == b""
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await server.stop()
        upstream_listener.close()
        await upstream_listener.wait_closed()


async def test_stop_disconnects_active_loggers() -> None:
    context = cert.build_server_ssl_context(*cert.generate_self_signed_cert_pem())
    server = FoxessTlsServer(Mock(), context)
    await server.start("127.0.0.1", 0)
    port = server.listener.sockets[0].getsockname()[1]
    async with _logger(port, "60MLAB000000001") as (reader, _):
        await asyncio.wait_for(server.stop(), 3)
        assert await reader.read() == b""


async def test_relay_waits_for_telemetry_and_strips_injected_write_echo(
    monkeypatch,
) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    monkeypatch.setattr(server_module, "STARTUP_READ_TIMEOUT", 0.5)

    pem = cert.generate_self_signed_cert_pem()
    context = cert.build_server_ssl_context(*pem)
    certificate = x509.load_pem_x509_certificate(pem[0].encode("ascii"))
    pin = certificate.fingerprint(hashes.SHA256()).hex()
    from_logger: asyncio.Queue[bytes] = asyncio.Queue()

    async def upstream(reader, writer):
        try:
            while True:
                await from_logger.put(await _read_frame(reader))
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    upstream_listener = await asyncio.start_server(
        upstream, "127.0.0.1", 0, ssl=context
    )
    callbacks = Mock()
    ready = asyncio.Event()
    callbacks.on_telemetry.side_effect = lambda *_: ready.set()
    server = FoxessTlsServer(callbacks, context)
    await server.start("127.0.0.1", 0)
    serial = "60MLAB000000001"
    port = server.listener.sockets[0].getsockname()[1]
    upstream_port = upstream_listener.sockets[0].getsockname()[1]
    server.configure(
        serial, RelayConfig(True, "127.0.0.1", upstream_port, pin), control_enabled=True
    )
    context_client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context_client.check_hostname = False
    context_client.verify_mode = ssl.CERT_NONE
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", port, ssl=context_client
        )
        try:
            registration = _frame(
                b"\x01\x00\x01\x31\x0f" + serial.encode() + b"\x05v1.31\x00\x00"
            )
            product = bytearray(108)
            product[42:50] = b"M1-800-E"
            product[76:80] = b"1.80"
            product_frame = protocol.make_frame(
                b"\x7e\x7e", b"\x01\0\0\0", 0, bytes(product), b"\xe7\xe7"
            )
            telemetry = protocol.make_frame(
                b"\x7e\x7e", b"\x02\0\0\0", 0, bytes(238), b"\xe7\xe7"
            )
            async with asyncio.timeout(3):
                writer.write(registration + product_frame)
                await writer.drain()
                assert await from_logger.get() == registration
                assert await from_logger.get() == product_frame
                await asyncio.sleep(server_module.STARTUP_READ_TIMEOUT + 0.1)
                callbacks.on_login.assert_not_called()
                writer.write(telemetry)
                await writer.drain()
                await ready.wait()
                assert await from_logger.get() == telemetry
                callbacks.on_login.assert_called_once_with(serial, "127.0.0.1")
                setpoint = asyncio.create_task(
                    server.async_set_active_power_limit(serial, 42)
                )
                injected = protocol.parse_frame(await _read_frame(reader))
                echo = protocol.make_frame(
                    injected.start,
                    b"\x92" + injected.device[1:],
                    injected.func,
                    injected.payload,
                    injected.end,
                )
                writer.write(echo + telemetry)
                await writer.drain()
                assert await setpoint == WriteResult.WRITE_CONFIRMED
                assert await from_logger.get() == telemetry
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await server.stop()
        upstream_listener.close()
        await upstream_listener.wait_closed()
