"""Track locally injected Active Power Limit transactions."""

import asyncio
import re
from enum import StrEnum

from . import protocol

ACTIVE_POWER_LIMIT_MIN_FIRMWARE = (1, 80)
ACTIVE_POWER_LIMIT_REGISTER = 0xCA5A
INJECTED_COUNTER_START = 0xF000
INJECTED_SESSION_MARKER = 0xAA


class WriteResult(StrEnum):
    WRITE_CONFIRMED = "confirmed"
    WRITE_REJECTED = "rejected"
    WRITE_TIMEOUT = "timeout"
    WRITE_NO_CONNECTION = "no_connection"


def supports_active_power_limit(model: str, firmware: str) -> bool:
    match = re.search(r"(?i)(?:^|[^0-9])v?(\d+)\.(\d+)(?:\.\d+)?", firmware.strip())
    return (
        model.strip().upper().startswith("M1")
        and match is not None
        and tuple(map(int, match.groups())) >= ACTIVE_POWER_LIMIT_MIN_FIRMWARE
    )


class LocalControl:
    """One transaction stream scoped to a single inverter session."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.counter = INJECTED_COUNTER_START
        self.pending: dict[bytes, tuple[int, asyncio.Future[WriteResult]]] = {}
        self.issued: set[bytes] = set()

    def is_our_frame(self, frame: protocol.Frame) -> bool:
        return (
            frame.start == b"\x7f\x7f"
            and frame.device[0] in (0x12, 0x92)
            and frame.device[1:] in self.issued
        )

    def handle_response(self, frame: protocol.Frame) -> None:
        if not (
            frame.valid_crc and self.is_our_frame(frame) and frame.device[0] == 0x92
        ):
            return
        pending = self.pending.get(frame.device[1:])
        if pending is None:
            return
        percent, future = pending
        if future.done():
            return
        if (
            frame.payload == bytes([1, 6, 0xCA, 0x5A, 0, percent])
            or frame.payload == b"\x01\x06"
        ):
            future.set_result(WriteResult.WRITE_CONFIRMED)
        elif len(frame.payload) == 3 and frame.payload[:2] == b"\x01\x86":
            future.set_result(WriteResult.WRITE_REJECTED)

    def close(self) -> None:
        for _, future in self.pending.values():
            if not future.done():
                future.set_result(WriteResult.WRITE_NO_CONNECTION)

    async def write_active_power_limit(
        self, percent: int, *, timeout: float = 10
    ) -> WriteResult:
        if type(percent) is not int or not 0 <= percent <= 100:
            raise ValueError("power limit must be an integer in 0..100")
        if self.writer.is_closing() or self.counter > 0xFFFF:
            return WriteResult.WRITE_NO_CONNECTION
        key = self.counter.to_bytes(2, "little") + bytes([INJECTED_SESSION_MARKER])
        self.counter += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = (percent, future)
        self.issued.add(key)
        try:
            async with asyncio.timeout(timeout):
                self.writer.write(
                    protocol.build_modbus_write_single(
                        b"\x12" + key, ACTIVE_POWER_LIMIT_REGISTER, percent
                    )
                )
                await self.writer.drain()
                return await future
        except TimeoutError:
            return WriteResult.WRITE_TIMEOUT
        except (OSError, EOFError):
            return WriteResult.WRITE_NO_CONNECTION
        finally:
            self.pending.pop(key, None)
