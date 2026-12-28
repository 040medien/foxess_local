"""Exercise the shared TLS server with simulated logger connections."""

import asyncio
import hashlib
import logging
import ssl
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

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


async def test_rejected_peer_leaves_session_and_power_limit_alone() -> None:
    serial = "60MLAB000000001"
    callbacks = Mock()
    callbacks.accept_peer.return_value = True
    server = FoxessTlsServer(
        callbacks, cert.build_server_ssl_context(*cert.generate_self_signed_cert_pem())
    )
    server.configure(serial, RelayConfig(), control_enabled=True)
    await server.start("127.0.0.1", 0)
    try:
        port = server.listener.sockets[0].getsockname()[1]
        async with _logger(port, serial):
            session = server.sessions[serial]
            pending = server.set_desired_active_power_limit(serial, 50)
            callbacks.reset_mock()
            callbacks.accept_peer.return_value = False
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
                async with _logger(port, serial):
                    pass
            callbacks.accept_peer.assert_called_once_with(serial, "127.0.0.1")
            assert server.sessions[serial] is session
            assert not session.writer.is_closing()
            assert server.pending_active_power_limit(serial) == (50, pending)
            callbacks.on_login.assert_not_called()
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


SERIAL = "60MLAB000000001"
REGISTRATION = _frame(b"\x01\x00\x02\x02\x0f" + SERIAL.encode() + b"\x05v2.02\0\0")
TELEMETRY = (
    Path(__file__).resolve().parents[1] / "fixtures" / "m1_telemetry.bin"
).read_bytes()


@asynccontextmanager
async def _relay_pair(*, wrong_pin=False, refused=False):
    """Run the actual TLS listener between a test logger and a controlled cloud."""
    pem = cert.generate_self_signed_cert_pem()
    context = cert.build_server_ssl_context(*pem)
    pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem[0])).hexdigest()
    connections = asyncio.Queue()
    writers = []

    def accept(reader, writer):
        writers.append(writer)
        connections.put_nowait((reader, writer))

    cloud = await asyncio.start_server(accept, "127.0.0.1", 0, ssl=context)
    port = cloud.sockets[0].getsockname()[1]
    if refused:
        cloud.close()
    server = FoxessTlsServer(Mock(), context)
    await server.start("127.0.0.1", 0)
    server.configure(
        SERIAL,
        RelayConfig(True, "127.0.0.1", port, "0" * 64 if wrong_pin else pin),
        control_enabled=False,
    )
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.check_hostname = False
    client.verify_mode = ssl.CERT_NONE

    async def register():
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.listener.sockets[0].getsockname()[1], ssl=client
        )
        writers.append(writer)
        writer.write(REGISTRATION)
        await writer.drain()
        return reader, writer

    try:
        async with asyncio.timeout(5):
            yield server, register, connections
    finally:
        cloud.close()
        for writer in writers:
            writer.close()
        await server.stop()
        await asyncio.gather(
            *(w.wait_closed() for w in writers), return_exceptions=True
        )
        await cloud.wait_closed()


async def _assert_local_fallback(server, reader, writer):
    received = asyncio.Event()
    server.callbacks.on_telemetry.side_effect = lambda *_: received.set()
    for payload in (None, bytes(4), bytes(1)):
        if payload is not None:
            writer.write(_frame(payload))
        assert protocol.parse_frame(await _read_frame(reader)).valid_crc
    writer.write(TELEMETRY)
    await received.wait()
    server.callbacks.on_relay_status.assert_called_with(SERIAL, "local_fallback")
    assert server.callbacks.on_telemetry.call_args.args[0] == SERIAL
    assert server.relay[SERIAL].enabled


@pytest.mark.parametrize("failure", ["refused", "pin", "timeout"])
async def test_relay_connect_failure_keeps_logger(failure, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG, logger=server_module.__name__)
    if failure == "timeout":
        monkeypatch.setattr(server_module, "RELAY_CONNECT_TIMEOUT", 0)
    async with _relay_pair(
        wrong_pin=failure == "pin", refused=failure == "refused"
    ) as (server, register, cloud):
        reader, writer = await register()
        await _assert_local_fallback(server, reader, writer)
        if failure == "pin":
            untrusted, _ = await cloud.get()
            assert await untrusted.read() == b""
            assert "certificate pin mismatch" in caplog.text
        else:
            assert (
                "ConnectionRefusedError" if failure == "refused" else "TimeoutError"
            ) in caplog.text
        assert "local fallback now" in caplog.text
        assert SERIAL not in caplog.text
        assert server.relay_backoff[SERIAL].delay == 30
        # A reconnect during cooldown must be answered without another TLS attempt.
        writer.close()
        reader, writer = await register()
        await _assert_local_fallback(server, reader, writer)
        assert server.relay_backoff[SERIAL].delay == 30
        assert cloud.empty()
        server.configure(SERIAL, RelayConfig(), control_enabled=False)
        assert not server.relay_backoff
        assert await reader.read() == b""
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "disabled")


@pytest.mark.parametrize("failure", ["early_eof", "timeout"])
async def test_relay_loss_uses_fresh_registration_then_recovers(
    failure, caplog, monkeypatch
):
    caplog.set_level(logging.DEBUG, logger=server_module.__name__)
    if failure == "timeout":
        monkeypatch.setattr(server_module, "RELAY_STARTUP_READ_TIMEOUT", 0.15)
    async with _relay_pair() as (server, register, cloud):
        reader, writer = await register()
        upstream, downstream = await cloud.get()
        assert await _read_frame(upstream) == REGISTRATION
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "connecting")
        if failure == "timeout":
            # Other frames must not reset the first-telemetry deadline.
            async def heartbeat():
                while not writer.is_closing():
                    writer.write(_frame(bytes(38)))
                    await asyncio.sleep(0.02)

            task = asyncio.create_task(heartbeat())
            try:
                assert await reader.read() == b""
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert "no first telemetry" in caplog.text
        else:
            downstream.close()
            assert await reader.read() == b""
            assert "closed the connection" in caplog.text
        await asyncio.gather(*tuple(server.tasks))
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "disconnected")
        server.callbacks.on_login.assert_not_called()
        retry = server.relay_backoff[SERIAL]
        retry.ready_at = 0  # Even a late reconnect must get one clean local bootstrap.
        reader, writer = await register()
        await _assert_local_fallback(server, reader, writer)
        assert cloud.empty()
        writer.close()
        reader, writer = await register()
        upstream, downstream = await cloud.get()
        assert await _read_frame(upstream) == REGISTRATION
        writer.write(TELEMETRY)
        assert await _read_frame(upstream) == TELEMETRY
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "connected")
        assert not server.relay_backoff


async def test_repeated_outages_back_off_without_delaying_local_login():
    async with _relay_pair(refused=True) as (server, register, _):
        for delay in (30, 60, 120, 240, 300, 300):
            reader, writer = await register()
            await _assert_local_fallback(server, reader, writer)
            assert server.relay_backoff[SERIAL].delay == delay
            server.relay_backoff[SERIAL].ready_at = 0
            writer.close()
            await writer.wait_closed()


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


REQUESTS = (REGISTRATION, _frame(bytes(4), b"\x2cabc"), _frame(bytes(1), b"\x2babc"))
ACKS = (
    _frame(b"\x01\x01\x01\0\0", b"\xaaXYZ"),
    _frame(b"", b"\xacXYZ"),
    _frame(b"\x01", b"\xabXYZ"),
)
MODULE = protocol.make_frame(
    b"~~", b"\x06\0\0\0", 0, b"M10300".ljust(38, b"\0"), b"\xe7\xe7"
)
MESH = protocol.make_frame(
    b"\x7f\x7f", b"\x3fabc", 1, b"\x01\x05\x01\x02\x0f60MLAB000000002", b"\xf7\xf7"
)
COMMAND = protocol.make_frame(
    b"\x7f\x7f", b"\x11abc", 1, bytes.fromhex("0104277e001c"), b"\xf7\xf7"
)


@pytest.mark.parametrize("failure", ["bad_ack", "timeout", "eof", "backpressure"])
async def test_live_recovery_keeps_logger_and_replays_only_startup(
    monkeypatch, failure
):
    monkeypatch.setattr(server_module, "RELAY_RETRY_MIN", 0.03)
    monkeypatch.setattr(server_module, "RELAY_CONNECT_TIMEOUT", 0.3)
    async with _relay_pair() as (server, register, cloud):
        reader, writer = await register()
        upstream, downstream = await cloud.get()
        for index, (request, ack) in enumerate(zip(REQUESTS, ACKS, strict=True)):
            if index:
                writer.write(request)
            assert await _read_frame(upstream) == request
            downstream.write(ack)
            assert await _read_frame(reader) == ack
        writer.write(MESH + MODULE + MODULE + TELEMETRY)
        for frame in (MESH, MODULE, MODULE, TELEMETRY):
            assert await _read_frame(upstream) == frame
        session = server.sessions[SERIAL]
        if failure == "backpressure":
            monkeypatch.setattr(
                session.upstream.transport, "get_write_buffer_size", lambda: 65536
            )
            writer.write(TELEMETRY)
        else:
            downstream.close()
        upstream, downstream = await cloud.get()
        assert await _read_frame(upstream) == REGISTRATION
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "local_fallback")
        if failure == "bad_ack":
            downstream.write(ACKS[1] + ACKS[2])
        elif failure != "timeout":
            downstream.close()
        writer.write(TELEMETRY)
        upstream, downstream = await cloud.get()
        assert server.relay_backoff[SERIAL].delay == 0.06
        for index, (request, ack) in enumerate(zip(REQUESTS, ACKS, strict=True)):
            assert await _read_frame(upstream) == request
            downstream.write(ack[:3])
            downstream.write(ack[3:] + (COMMAND if index == 2 else b""))
        assert await _read_frame(reader) == COMMAND
        for frame in (MESH, MODULE, MODULE):
            assert await _read_frame(upstream) == frame
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "local_fallback")
        writer.write(TELEMETRY)
        assert await _read_frame(upstream) == TELEMETRY
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "connected")
        assert server.sessions[SERIAL] is session
        assert not server.relay_backoff
        assert server.callbacks.on_telemetry.call_count == 3 + (
            failure == "backpressure"
        )
        server.callbacks.on_login.assert_called_once()
        server.callbacks.on_disconnect.assert_not_called()


async def test_local_bootstrap_recovery_cancelled_on_disable(monkeypatch):
    monkeypatch.setattr(server_module, "RELAY_RETRY_MIN", 0.03)
    async with _relay_pair() as (server, register, cloud):
        _, _first = await register()
        upstream, downstream = await cloud.get()
        assert await _read_frame(upstream) == REGISTRATION
        downstream.close()
        await asyncio.gather(*tuple(server.tasks))
        reader, writer = await register()
        for index, request in enumerate(REQUESTS):
            if index:
                writer.write(request)
            assert protocol.parse_frame(await _read_frame(reader)).valid_crc
        writer.write(TELEMETRY)
        upstream, downstream = await cloud.get()
        assert await _read_frame(upstream) == REGISTRATION
        server.configure(SERIAL, RelayConfig(), control_enabled=False)
        assert await upstream.read() == b""
        assert await reader.read() == b""
        assert not server.relay_backoff
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "disabled")


async def test_initial_refusal_recovers_without_second_logger_login(monkeypatch):
    monkeypatch.setattr(server_module, "RELAY_RETRY_MIN", 0.03)
    connect = server_module.Session.connect_upstream
    attempts = 0

    async def refuse_once(session, config):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionRefusedError
        return await connect(session, config)

    monkeypatch.setattr(server_module.Session, "connect_upstream", refuse_once)
    async with _relay_pair() as (server, register, cloud):
        reader, writer = await register()
        for index, request in enumerate(REQUESTS):
            if index:
                writer.write(request)
            assert protocol.parse_frame(await _read_frame(reader)).valid_crc
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "local_fallback")
        upstream, downstream = await cloud.get()
        report = asyncio.Event()
        server.callbacks.on_telemetry.side_effect = lambda *_: report.set()
        for request, ack in zip(REQUESTS, ACKS, strict=True):
            assert await _read_frame(upstream) == request
            # Keep delivering local reports even when the ACK is outstanding.
            report.clear()
            writer.write(TELEMETRY)
            await report.wait()
            downstream.write(ack)
        downstream.write(COMMAND)
        assert await _read_frame(reader) == COMMAND
        writer.write(TELEMETRY)
        assert await _read_frame(upstream) == TELEMETRY
        assert server.callbacks.on_telemetry.call_count == 4
        server.callbacks.on_login.assert_called_once()
        server.callbacks.on_disconnect.assert_not_called()
        server.callbacks.on_relay_status.assert_called_with(SERIAL, "connected")
