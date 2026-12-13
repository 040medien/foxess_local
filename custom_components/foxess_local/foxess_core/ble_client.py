"""FoxESS commissioning over an established Bleak connection."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Self

from bleak import BleakClient

from . import ble_protocol as ble
from . import protocol


class BleSession:
    def __init__(self, client: BleakClient, expected_serial: str) -> None:
        self.client = client
        self.expected_serial = expected_serial
        self._buffer = bytearray()
        self._frames: asyncio.Queue[protocol.Frame] = asyncio.Queue()
        self._tail: bytes | None = None

    async def __aenter__(self) -> Self:
        await self.client.start_notify(ble.CHAR_UUID, self._notify)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._tail = None
        if self.client.is_connected:
            await self.client.stop_notify(ble.CHAR_UUID)

    def _notify(self, _characteristic: object, data: bytearray) -> None:
        self._buffer.extend(data)
        for frame in protocol.extract_frames(self._buffer):
            if frame.valid_crc:
                self._frames.put_nowait(frame)

    async def _receive(
        self, start: bytes, function: int | None = None, *, timeout: float = 10
    ) -> protocol.Frame:
        async with asyncio.timeout(timeout):
            while True:
                frame = await self._frames.get()
                if frame.start == start and (
                    function is None or frame.func == function
                ):
                    return frame

    async def _write(self, data: bytes) -> None:
        await self.client.write_gatt_char(ble.CHAR_UUID, data, response=False)

    def _device_tail(self) -> bytes:
        if self._tail is None:
            raise ble.ProvisioningError("bootstrap required")
        return self._tail

    async def async_bootstrap(self) -> None:
        responder = protocol.BootstrapResponder()
        registration = await self._receive(b"\x7e\x7e", timeout=15)
        if protocol.registration_serial(registration) != self.expected_serial:
            raise ble.ProvisioningError("unexpected logger identity")
        frame = registration
        while responder.step < 3:
            response = responder.response_for(frame)
            if response is None:
                raise ble.ProvisioningError("unexpected bootstrap frame")
            await self._write(response)
            if responder.step < 3:
                frame = await self._receive(b"\x7e\x7e")
        self._tail = ble.derive_device_tail(registration)

    async def async_scan_wifi(self) -> list[ble.ScannedNetwork]:
        await self._write(ble.make_scan_request(self._device_tail()))
        return ble.parse_scan_response(
            await self._receive(b"\x7f\x7f", ble.FN_SCAN, timeout=20)
        )

    async def async_set_endpoint(self, ipv4: str, port: int) -> None:
        await self._write(ble.make_set_endpoint(self._device_tail(), ipv4, port))
        # A proxy can acknowledge enqueueing a write-without-response before
        # its radio sends it. Keep the link open until it has had time to send.
        await asyncio.sleep(1)

    async def async_provision_wifi(self, ssid: str, passphrase: str) -> None:
        tail = self._device_tail()
        credentials = ble.make_set_credentials(tail, ssid, passphrase)
        await self._write(ble.make_select_network(tail))
        await self._receive(b"\x7f\x7f", ble.FN_SELECT, timeout=5)
        await self._write(credentials)
        await self._receive(b"\x7f\x7f", ble.FN_SET_CREDS, timeout=5)
        await self._write(ble.make_commit(tail))

    async def async_commission_wifi_and_endpoint(
        self,
        ssid: str,
        passphrase: str,
        ipv4: str,
        port: int,
        *,
        reconnect_and_set: Callable[[str, int], Awaitable[None]] | None = None,
    ) -> None:
        """Use one session, or delegate endpoint submission to a fresh session."""
        tail = self._device_tail()
        ble.make_set_credentials(tail, ssid, passphrase)
        ble.make_set_endpoint(tail, ipv4, port)
        if reconnect_and_set is None:
            await self.async_set_endpoint(ipv4, port)
        await self.async_provision_wifi(ssid, passphrase)
        if reconnect_and_set is not None:
            await reconnect_and_set(ipv4, port)
