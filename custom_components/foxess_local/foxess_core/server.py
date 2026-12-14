"""Shared TLS listener for FoxESS loggers."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from . import protocol as p
from .local_control import LocalControl, WriteResult, supports_active_power_limit
from .telemetry import (
    Telemetry,
    decode_telemetry,
    fault_code_for,
    supports_ac_fault_history,
    u16,
)

_LOGGER = logging.getLogger(__name__)
STARTUP_READ_TIMEOUT = 15
RELAY_STARTUP_READ_TIMEOUT = 120
FOXESS_UPSTREAM_CERT_SHA256 = (
    "0ff6d2d0b548f0a03dced31ce7621a8c9497bdc074d723bc152094e4d299c1b7"
)


@dataclass(frozen=True)
class RelayConfig:
    enabled: bool = False
    host: str = "8.209.116.72"
    port: int = 14431
    cert_sha256: str = FOXESS_UPSTREAM_CERT_SHA256


class FoxessServerCallbacks(Protocol):
    def on_login(self, serial: str, peer_ip: str) -> None: ...
    def on_telemetry(self, serial: str, telemetry: Telemetry) -> None: ...
    def on_module_info(self, serial: str, info: dict[str, str]) -> None: ...
    def on_mesh_role(self, serial: str, role: str, root_serial: str) -> None: ...
    def on_power_limit(self, serial: str, percent: int) -> None: ...
    def on_disconnect(self, serial: str) -> None: ...


def expected_disconnect_reason(error: BaseException) -> str | None:
    if isinstance(error, (ConnectionError, EOFError)):
        return "connection lost"
    if isinstance(error, (TimeoutError, ssl.SSLError)):
        return str(error) or type(error).__name__
    return None


class FoxessTlsServer:
    def __init__(
        self, callbacks: FoxessServerCallbacks, ssl_context: ssl.SSLContext
    ) -> None:
        self.callbacks = callbacks
        self.ssl_context = ssl_context
        self.listener: asyncio.Server | None = None
        self.sessions: dict[str, Session] = {}
        self.tasks: set[asyncio.Task] = set()
        self.relay: dict[str, RelayConfig] = {}
        self.relay_backoff: dict[str, tuple[float, float]] = {}
        self.control_enabled: set[str] = set()
        self.desired: dict[str, tuple[int, int]] = {}
        self.applied: dict[str, int] = {}
        self._generation = 0

    async def start(self, host: str = "0.0.0.0", port: int = 14431) -> None:
        if self.listener is not None:
            raise RuntimeError("listener already started")
        self.listener = await asyncio.start_server(
            self._accept,
            host,
            port,
            ssl=self.ssl_context,
            ssl_handshake_timeout=15,
            ssl_shutdown_timeout=3,
        )

    async def stop(self) -> None:
        listener, self.listener = self.listener, None
        if listener is not None:
            listener.close()
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if listener is not None:
            await listener.wait_closed()

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.create_task(Session(self, reader, writer).run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def configure(
        self, serial: str, relay: RelayConfig, *, control_enabled: bool
    ) -> None:
        old_relay = self.relay.get(serial, RelayConfig())
        self.relay[serial] = relay
        if relay != old_relay:
            self.relay_backoff.pop(serial, None)
            if session := self.sessions.get(serial):
                session.close()
        if control_enabled:
            self.control_enabled.add(serial)
        else:
            self.control_enabled.discard(serial)
            self.desired.pop(serial, None)
            self.applied.pop(serial, None)

    def set_desired_active_power_limit(self, serial: str, percent: int) -> int:
        if type(percent) is not int or not 0 <= percent <= 100:
            raise ValueError("power limit must be an integer in 0..100")
        self._generation += 1
        self.desired[serial] = (percent, self._generation)
        return self._generation

    def mark_active_power_limit_applied(self, serial: str, generation: int) -> None:
        pending = self.desired.get(serial)
        if pending and pending[1] == generation:
            self.applied[serial] = generation
            if callback := getattr(self.callbacks, "on_power_limit", None):
                callback(serial, pending[0])

    def pending_active_power_limit(self, serial: str) -> tuple[int, int] | None:
        pending = self.desired.get(serial)
        return pending if pending and self.applied.get(serial) != pending[1] else None

    async def async_set_active_power_limit(
        self, serial: str, percent: int
    ) -> WriteResult:
        session = self.sessions.get(serial)
        if serial not in self.control_enabled or (
            session and not session.supports_control
        ):
            return WriteResult.WRITE_REJECTED
        generation = self.set_desired_active_power_limit(serial, percent)
        if session is None:
            return WriteResult.WRITE_NO_CONNECTION
        return await session.apply_power_limit(percent, generation)


class Session:
    def __init__(
        self,
        server: FoxessTlsServer,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.server = server
        self.reader = reader
        self.writer = writer
        self.control = LocalControl(writer)
        self.bootstrap = p.BootstrapResponder()
        self.serial = ""
        self.info: dict[str, str] = {}
        self.role = self.root = ""
        self.fault_code = self.fault_timestamp = ""
        self.fault_active = False
        self.logged_in = False
        self.upstream: asyncio.StreamWriter | None = None
        self.downstream_task: asyncio.Task | None = None
        self.retry_task: asyncio.Task | None = None
        self.write_lock = asyncio.Lock()

    @property
    def supports_control(self) -> bool:
        return supports_active_power_limit(
            self.info.get("model", ""), self.info.get("firmware", "")
        )

    def close(self) -> None:
        self.control.close()
        self.writer.close()

    async def run(self) -> None:
        buffer = bytearray()
        try:
            while not self.writer.is_closing():
                if self.logged_in:
                    chunk = await self.reader.read(4096)
                else:
                    # An established relay may wait a full reporting interval
                    # for the first telemetry frame after a reconnect.
                    timeout = (
                        RELAY_STARTUP_READ_TIMEOUT
                        if self.upstream is not None
                        else STARTUP_READ_TIMEOUT
                    )
                    async with asyncio.timeout(timeout):
                        chunk = await self.reader.read(4096)
                if not chunk:
                    break
                buffer.extend(chunk)
                for frame in p.extract_frames(buffer):
                    if frame.valid_crc and not self.writer.is_closing():
                        await self.handle_frame(frame)
        except (OSError, EOFError, TimeoutError) as error:
            if expected_disconnect_reason(error):
                _LOGGER.debug("FoxESS session ended: %s", error)
            else:
                _LOGGER.warning("FoxESS session failed: %s", error)
        finally:
            self.close()
            if self.server.sessions.get(self.serial) is self:
                del self.server.sessions[self.serial]
                if self.logged_in:
                    self.server.callbacks.on_disconnect(self.serial)
            tasks = [task for task in (self.downstream_task, self.retry_task) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.upstream:
                self.upstream.close()
            await asyncio.gather(
                *(
                    writer.wait_closed()
                    for writer in (self.writer, self.upstream)
                    if writer
                ),
                return_exceptions=True,
            )

    async def connect_upstream(self, config: RelayConfig) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        loop = asyncio.get_running_loop()
        _, ready_at = self.server.relay_backoff.get(self.serial, (0, 0))
        await asyncio.sleep(max(0, ready_at - loop.time()))
        try:
            async with asyncio.timeout(10):
                reader, self.upstream = await asyncio.open_connection(
                    config.host, config.port, ssl=context, ssl_shutdown_timeout=3
                )
            ssl_object = self.upstream.get_extra_info("ssl_object")
            digest = hashlib.sha256(
                ssl_object.getpeercert(binary_form=True)
            ).hexdigest()
            if not hmac.compare_digest(digest, config.cert_sha256.lower()):
                raise ssl.SSLError("FoxCloud certificate pin mismatch")
        except (OSError, TimeoutError):
            self.record_relay_failure()
            raise
        self.downstream_task = asyncio.create_task(self.relay_downlink(reader))

    def record_relay_failure(self) -> None:
        delay, _ = self.server.relay_backoff.get(self.serial, (0, 0))
        delay = min(max(delay * 2, 1), 30)
        self.server.relay_backoff[self.serial] = (
            delay,
            asyncio.get_running_loop().time() + delay,
        )

    async def relay_downlink(self, reader: asyncio.StreamReader) -> None:
        try:
            while data := await reader.read(4096):
                self.writer.write(data)
                await self.writer.drain()
        except (OSError, TimeoutError) as error:
            _LOGGER.debug("FoxCloud downlink ended: %s", error)
        finally:
            if not self.writer.is_closing():
                self.record_relay_failure()
                self.close()

    async def handle_frame(self, frame: p.Frame) -> None:
        if self.control.is_our_frame(frame):
            self.control.handle_response(frame)
            return
        if not self.serial:
            serial = p.registration_serial(frame) or p.relay_registration_serial(frame)
            if not serial or not serial.isalnum():
                return
            relay = self.server.relay.get(serial, RelayConfig())
            if not p.is_registration(frame) and not relay.enabled:
                return
            self.serial = serial
            if previous := self.server.sessions.get(serial):
                previous.close()
            self.server.sessions[serial] = self
            if relay.enabled:
                await self.connect_upstream(relay)
        if self.upstream:
            self.upstream.write(frame.raw)
            await self.upstream.drain()
            if not self.logged_in and p.is_telemetry(frame):
                self.login()
                self.server.relay_backoff.pop(self.serial, None)
        elif response := self.bootstrap.response_for(frame):
            self.writer.write(response)
            await self.writer.drain()
            if self.bootstrap.step == 3:
                self.login()
        if p.is_product_info(frame):
            self.info.update(p.product_info(frame))
            self.server.callbacks.on_module_info(self.serial, self.info.copy())
            self.schedule_retry()
        elif p.is_module_info(frame):
            self.info["module"] = p.module_info(frame)
            self.server.callbacks.on_module_info(self.serial, self.info.copy())
        elif p.is_mesh_root_frame(frame):
            self.role, self.root = "root", ""
            self.server.callbacks.on_mesh_role(self.serial, self.role, self.root)
        elif p.is_mesh_follower_frame(frame) and (root := p.mesh_peer_serial(frame)):
            self.role, self.root = "follower", root
            self.server.callbacks.on_mesh_role(self.serial, self.role, self.root)
        elif self.logged_in and p.is_telemetry(frame):
            self.telemetry(frame.payload)

    def login(self) -> None:
        self.logged_in = True
        self.server.callbacks.on_login(
            self.serial, self.writer.get_extra_info("peername")[0]
        )
        self.schedule_retry()

    def telemetry(self, payload: bytes) -> None:
        model = self.info.get("model", "")
        if supports_ac_fault_history(model):
            words = tuple(u16(payload, offset) for offset in (100, 102, 104, 106))
            word_98 = u16(payload, 98)
            active = bool(word_98 or any(words))
            if active:
                code = fault_code_for(words, word_98)
                if code and (not self.fault_active or code != self.fault_code):
                    self.fault_code = code
                    self.fault_timestamp = datetime.now(UTC).isoformat()
            self.fault_active = active
        self.server.callbacks.on_telemetry(
            self.serial,
            decode_telemetry(
                payload,
                self.serial,
                model,
                self.info.get("firmware", ""),
                self.info.get("module", ""),
                self.fault_code,
                self.fault_timestamp,
                self.role,
                self.root,
            ),
        )

    def schedule_retry(self) -> None:
        if self.retry_task is not None and not self.retry_task.done():
            return
        if (
            self.logged_in
            and self.supports_control
            and (pending := self.server.pending_active_power_limit(self.serial))
        ):
            self.retry_task = asyncio.create_task(self.apply_power_limit(*pending))

    async def apply_power_limit(self, percent: int, generation: int) -> WriteResult:
        async with self.write_lock:
            if (
                not self.logged_in
                or self.server.sessions.get(self.serial) is not self
                or self.writer.is_closing()
            ):
                return WriteResult.WRITE_NO_CONNECTION
            if (
                self.serial not in self.server.control_enabled
                or self.server.desired.get(self.serial) != (percent, generation)
            ):
                return WriteResult.WRITE_REJECTED
            result = await self.control.write_active_power_limit(percent)
            if result == WriteResult.WRITE_CONFIRMED:
                self.server.mark_active_power_limit_applied(self.serial, generation)
            return result
