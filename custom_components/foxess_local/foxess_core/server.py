"""Shared TLS listener for FoxESS loggers."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from itertools import count
from typing import Protocol

from . import protocol as p
from .local_control import LocalControl, WriteResult, supports_active_power_limit
from .relay import RelayStartup
from .telemetry import (
    Telemetry,
    decode_telemetry,
    fault_code_for,
    supports_ac_fault_history,
    u16,
)

_LOGGER = logging.getLogger(__name__)
_SESSION_IDS = count(1)
STARTUP_READ_TIMEOUT = 15
# Allow a full five-minute reporting interval plus startup overhead.
RELAY_STARTUP_READ_TIMEOUT = 330
RELAY_CONNECT_TIMEOUT = 10
RELAY_RETRY_MIN = 30
RELAY_RETRY_MAX = 300
FOXESS_UPSTREAM_CERT_SHA256 = (
    "0ff6d2d0b548f0a03dced31ce7621a8c9497bdc074d723bc152094e4d299c1b7"
)


@dataclass(frozen=True)
class RelayConfig:
    enabled: bool = False
    host: str = "8.209.116.72"
    port: int = 14431
    cert_sha256: str = FOXESS_UPSTREAM_CERT_SHA256


class RelayStatus(StrEnum):
    DISABLED = "disabled"
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    LOCAL_FALLBACK = "local_fallback"


@dataclass
class RelayRetry:
    delay: float
    ready_at: float
    local_next: bool


class FoxessServerCallbacks(Protocol):
    def accept_peer(self, serial: str, peer_ip: str) -> bool: ...
    def on_relay_status(self, serial: str, status: RelayStatus) -> None: ...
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
        self.relay_backoff: dict[str, RelayRetry] = {}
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
            self.callbacks.on_relay_status(
                serial,
                RelayStatus.DISCONNECTED if relay.enabled else RelayStatus.DISABLED,
            )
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
        self.session_id = next(_SESSION_IDS)
        self.received_telemetry = False
        self.server = server
        self.reader = reader
        self.writer = writer
        self.peer_ip: str = (writer.get_extra_info("peername") or ("",))[0]
        self.control = LocalControl(writer)
        self.bootstrap = p.BootstrapResponder()
        self.serial = ""
        self.info: dict[str, str] = {}
        self.role = self.root = ""
        self.fault_code = self.fault_timestamp = ""
        self.fault_active = False
        self.logged_in = False
        self.relay_enabled = False
        self.relay_deadline: float | None = None
        self.upstream: asyncio.StreamWriter | None = None
        self.downstream_task: asyncio.Task | None = None
        self.startup = RelayStartup()
        self.waiting_for_report = False
        self.retry_task: asyncio.Task | None = None
        self.write_lock = asyncio.Lock()

    @property
    def supports_control(self) -> bool:
        return supports_active_power_limit(
            self.info.get("model", ""), self.info.get("firmware", "")
        )

    def debug(self, message: str, *args: object) -> None:
        _LOGGER.debug("Session %d: " + message, self.session_id, *args)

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
                    deadline = self.relay_deadline
                    if deadline is None:
                        deadline = (
                            asyncio.get_running_loop().time() + STARTUP_READ_TIMEOUT
                        )
                    try:
                        async with asyncio.timeout_at(deadline):
                            chunk = await self.reader.read(4096)
                    except TimeoutError:
                        if self.upstream:
                            self.record_relay_failure(
                                f"no first telemetry within {RELAY_STARTUP_READ_TIMEOUT}s"
                            )
                        else:
                            self.debug(
                                "Logger startup timed out at step %d",
                                self.bootstrap.step,
                            )
                        break
                if not chunk:
                    if self.upstream and not self.logged_in:
                        self.record_relay_failure(
                            "logger disconnected before first telemetry"
                        )
                    break
                buffer.extend(chunk)
                for frame in p.extract_frames(buffer):
                    if frame.valid_crc and not self.writer.is_closing():
                        await self.handle_frame(frame)
        except (OSError, EOFError, TimeoutError) as error:
            if self.upstream and not self.logged_in:
                self.record_relay_failure(
                    f"startup interrupted: {type(error).__name__}"
                )
            if reason := expected_disconnect_reason(error):
                self.debug("FoxESS session ended: %s", reason)
            else:
                _LOGGER.warning("FoxESS session failed: %s", error)
        finally:
            self.close()
            if self.server.sessions.get(self.serial) is self:
                del self.server.sessions[self.serial]
                if self.server.relay.get(self.serial, RelayConfig()).enabled:
                    self.server.callbacks.on_relay_status(
                        self.serial, RelayStatus.DISCONNECTED
                    )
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

    async def connect_upstream(
        self, config: RelayConfig
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        async with asyncio.timeout(RELAY_CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_connection(
                config.host, config.port, ssl=context, ssl_shutdown_timeout=3
            )
        try:
            ssl_object = writer.get_extra_info("ssl_object")
            certificate = (
                ssl_object.getpeercert(binary_form=True) if ssl_object else None
            )
            if not certificate:
                raise ssl.SSLError("FoxCloud certificate missing")
            digest = hashlib.sha256(certificate).hexdigest()
            if not hmac.compare_digest(digest, config.cert_sha256.lower()):
                raise ssl.SSLError("FoxCloud certificate pin mismatch")
        except (OSError, ValueError):
            writer.close()
            await asyncio.gather(writer.wait_closed(), return_exceptions=True)
            raise
        return reader, writer

    def attach(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.upstream = writer
        self.relay_deadline = (
            asyncio.get_running_loop().time() + RELAY_STARTUP_READ_TIMEOUT
        )
        self.waiting_for_report = True
        self.downstream_task = asyncio.create_task(self.relay_downlink(reader, writer))
        self.debug("FoxCloud TLS verified, waiting for first telemetry")

    async def start_relay(self, config: RelayConfig) -> None:
        retry = self.server.relay_backoff.get(self.serial)
        if retry and (
            retry.local_next or asyncio.get_running_loop().time() < retry.ready_at
        ):
            retry.local_next = False
            self.debug("FoxCloud retry deferred, using local bootstrap")
            return
        self.debug("Connecting to FoxCloud (timeout %ss)", RELAY_CONNECT_TIMEOUT)
        self.server.callbacks.on_relay_status(self.serial, RelayStatus.CONNECTING)
        try:
            self.attach(*await self.connect_upstream(config))
        except (OSError, EOFError, TimeoutError, ValueError) as error:
            # Nothing has been forwarded. The original registration is still valid.
            # Socket errors can include the configured address.
            detail = (
                str(error) if isinstance(error, ssl.SSLError) else type(error).__name__
            )
            self.record_relay_failure(f"connection failed: {detail}")

    def record_relay_failure(self, reason: str) -> None:
        if (
            self.writer.is_closing()
            or self.server.sessions.get(self.serial) is not self
        ):
            return
        previous = self.server.relay_backoff.get(self.serial)
        delay = (
            min(previous.delay * 2, RELAY_RETRY_MAX) if previous else RELAY_RETRY_MIN
        )
        # Once upstream owns the exchange, never inject a local ACK mid-session.
        # Reserve one fresh registration for fallback even after a slow reconnect.
        local_next = self.upstream is not None and not self.logged_in
        self.server.relay_backoff[self.serial] = RelayRetry(
            delay, asyncio.get_running_loop().time() + delay, local_next
        )
        self.debug(
            "FoxCloud %s, local fallback %s, retry after %ss",
            reason,
            "on next registration" if local_next else "now",
            delay,
        )

    def current(self) -> bool:
        return (
            not self.writer.is_closing()
            and self.server.sessions.get(self.serial) is self
        )

    def relay_lost(self, writer: asyncio.StreamWriter, reason: str) -> None:
        if writer is not self.upstream or not self.current():
            return
        self.record_relay_failure(reason)
        writer.close()
        if not self.logged_in:
            # The logger may still be waiting for a cloud ACK.
            self.close()
            return
        self.upstream = None
        self.server.callbacks.on_relay_status(self.serial, RelayStatus.LOCAL_FALLBACK)
        if self.downstream_task is not asyncio.current_task() and self.downstream_task:
            self.downstream_task.cancel()
        self.schedule_recovery()

    def schedule_recovery(self) -> None:
        if self.startup.ready:
            self.downstream_task = asyncio.create_task(self.recover())
        else:
            self.debug(
                "Incomplete FoxCloud startup cache, waiting for new registration"
            )

    async def recover(self) -> None:
        config = self.server.relay[self.serial]
        while self.current():
            retry = self.server.relay_backoff[self.serial]
            await asyncio.sleep(
                max(0, retry.ready_at - asyncio.get_running_loop().time())
            )
            if not self.current():
                return
            self.debug(
                "Retrying FoxCloud with %d startup announcements",
                len(self.startup.metadata),
            )
            writer = None
            try:
                reader, writer = await self.connect_upstream(config)
                async with asyncio.timeout(RELAY_CONNECT_TIMEOUT):
                    await self.startup.replay(reader, writer)
                if not self.current():
                    return
                self.attach(reader, writer)
                self.debug("FoxCloud startup replay acknowledged")
                return
            except (OSError, EOFError, ValueError) as error:
                self.record_relay_failure(f"recovery failed: {type(error).__name__}")
            finally:
                if writer is not None and writer is not self.upstream:
                    writer.close()

    async def relay_downlink(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        reason = "closed the connection"
        try:
            while self.current() and writer is self.upstream:
                data = await reader.read(4096)
                if not data:
                    break
                if not self.current() or writer is not self.upstream:
                    return
                self.debug("FoxCloud downlink (%d bytes)", len(data))
                self.writer.write(data)
                await self.writer.drain()
        except (OSError, TimeoutError) as error:
            reason = f"downlink failed: {type(error).__name__}"
        finally:
            self.relay_lost(writer, reason)

    def forward(self, frame: p.Frame, writer: asyncio.StreamWriter) -> None:
        # Never block the logger reader on a stalled cloud transport.
        try:
            if writer.is_closing() or writer.transport.get_write_buffer_size() >= 65536:
                raise ConnectionError("cloud transport stalled")
            writer.write(frame.raw)
        except OSError as error:
            self.relay_lost(writer, f"uplink failed: {type(error).__name__}")
            return
        if p.is_telemetry(frame) and self.waiting_for_report:
            self.waiting_for_report = False
            self.server.relay_backoff.pop(self.serial, None)
            if not self.logged_in:
                self.login()
            else:
                self.server.callbacks.on_relay_status(
                    self.serial, RelayStatus.CONNECTED
                )
                self.debug("FoxCloud relay recovered on fresh telemetry")
        elif frame.family == "7f":
            self.debug(
                "FoxCloud uplink type 0x%02x (%d bytes)",
                frame.device[0],
                len(frame.raw),
            )

    async def handle_frame(self, frame: p.Frame) -> None:
        if self.control.is_our_frame(frame):
            self.control.handle_response(frame)
            return
        if not self.serial:
            serial = p.startup_registration_serial(frame)
            if not serial:
                return
            # Check before touching the current session, relay or power limit.
            if not self.server.callbacks.accept_peer(serial, self.peer_ip):
                self.debug("Logger registration rejected: unconfirmed address")
                self.close()
                return
            relay = self.server.relay.get(serial, RelayConfig())
            self.serial = serial
            if previous := self.server.sessions.get(serial):
                previous.close()
            self.server.sessions[serial] = self
            self.relay_enabled = relay.enabled
            self.debug("Logger registration accepted (relay=%s)", relay.enabled)
            if relay.enabled:
                await self.start_relay(relay)
                if (
                    self.server.sessions.get(serial) is not self
                    or self.writer.is_closing()
                ):
                    return
        if self.relay_enabled and not self.received_telemetry:
            self.startup.observe(frame)
        if self.upstream:
            self.forward(frame, self.upstream)
        elif not self.logged_in and (response := self.bootstrap.response_for(frame)):
            self.writer.write(response)
            await self.writer.drain()
            if (
                self.writer.is_closing()
                or self.server.sessions.get(self.serial) is not self
            ):
                return
            if self.bootstrap.step == 3:
                self.login()
                if self.relay_enabled:
                    self.schedule_recovery()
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
            if not self.received_telemetry:
                self.received_telemetry = True
                self.debug(
                    "First telemetry received (%s)",
                    "relay" if self.upstream else "local",
                )
            self.telemetry(frame.payload)

    def login(self) -> None:
        self.logged_in = True
        if self.relay_enabled:
            status = (
                RelayStatus.CONNECTED if self.upstream else RelayStatus.LOCAL_FALLBACK
            )
            self.server.callbacks.on_relay_status(self.serial, status)
            self.debug("FoxCloud relay status: %s", status)
        self.server.callbacks.on_login(self.serial, self.peer_ip)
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
