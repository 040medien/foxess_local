"""Home Assistant lifecycle and event routing for the shared listener."""

import asyncio
import ssl
from collections.abc import Callable

from homeassistant.config_entries import (
    SOURCE_INTEGRATION_DISCOVERY,
    ConfigEntry,
    ConfigSubentry,
)
from homeassistant.const import CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import (
    DEFAULT_PORT,
    DEFAULT_STALENESS_SECONDS,
    DOMAIN,
    INVERTER,
    STORAGE_KEY_TLS,
)
from .coordinator import FoxessInverterCoordinator
from .foxess_core.cert import build_server_ssl_context, generate_self_signed_cert_pem
from .foxess_core.server import FoxessTlsServer, RelayConfig, RelayStatus
from .foxess_core.telemetry import Telemetry


class FoxessHub:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinators: dict[str, FoxessInverterCoordinator] = {}
        self.login_generation: dict[str, int] = {}
        self.peers: dict[str, str] = {}
        self._waiters: dict[str, set[asyncio.Future[None]]] = {}
        self._discovery_tasks: dict[str, asyncio.Task] = {}
        self._approved_serials: set[str] = set()
        self.commissioning: set[str] = set()
        self.platform_listeners: set[Callable[[], None]] = set()
        self.server: FoxessTlsServer

    async def async_start(self) -> None:
        store = Store(self.hass, 1, STORAGE_KEY_TLS, private=True)
        data = await store.async_load()
        try:
            if not isinstance(data, dict):
                raise TypeError("missing certificate")
            context = await self.hass.async_add_executor_job(
                build_server_ssl_context, data["cert"], data["key"]
            )
        except (KeyError, TypeError, ValueError, ssl.SSLError):
            cert, key = await self.hass.async_add_executor_job(
                generate_self_signed_cert_pem
            )
            context = await self.hass.async_add_executor_job(
                build_server_ssl_context, cert, key
            )
            await store.async_save({"cert": cert, "key": key})
        self.server = FoxessTlsServer(self, context)
        self.async_sync_entries()
        await self.server.start(port=self.entry.data.get(CONF_PORT, DEFAULT_PORT))

    async def async_stop(self) -> None:
        for task in tuple(self._discovery_tasks.values()):
            task.cancel()
        await asyncio.gather(*self._discovery_tasks.values(), return_exceptions=True)
        await self.server.stop()
        for coordinator in self.coordinators.values():
            coordinator.cancel_stale_timer()

    @callback
    def coordinator(self, serial: str) -> FoxessInverterCoordinator:
        if serial not in self.coordinators:
            self.coordinators[serial] = FoxessInverterCoordinator(
                self.hass,
                serial,
                self.entry.options.get("staleness", DEFAULT_STALENESS_SECONDS),
                self.entry,
            )
        return self.coordinators[serial]

    @callback
    def async_sync_entries(self) -> None:
        approved = {
            subentry.data["serial"] for subentry in self.entry.subentries.values()
        }
        for serial in self._approved_serials - approved:
            self.server.configure(serial, RelayConfig(), control_enabled=False)
        self._approved_serials = approved
        for subentry in self.entry.subentries.values():
            data = subentry.data
            serial = data["serial"]
            self.coordinator(serial)
            relay = RelayConfig(
                enabled=data.get("relay", False),
                host=data.get("relay_host", RelayConfig.host),
                port=data.get("relay_port", RelayConfig.port),
            )
            self.server.configure(
                serial, relay, control_enabled=data.get("control", False)
            )
        for listener in self.platform_listeners:
            listener()

    def approved(self, serial: str) -> bool:
        return any(item.unique_id == serial for item in self.entry.subentries.values())

    async def async_wait_for_login(
        self, serial: str, timeout: float, *, after: int = 0
    ) -> None:
        if self.login_generation.get(serial, 0) > after:
            return
        future = asyncio.get_running_loop().create_future()
        waiters = self._waiters.setdefault(serial, set())
        waiters.add(future)
        try:
            async with asyncio.timeout(timeout):
                await future
        finally:
            waiters.discard(future)
            if not waiters:
                self._waiters.pop(serial, None)

    @callback
    def on_relay_status(self, serial: str, status: RelayStatus) -> None:
        coordinator = self.coordinator(serial)
        coordinator.relay_status = status
        coordinator.async_update_listeners()

    @callback
    def on_login(self, serial: str, peer_ip: str) -> None:
        self.login_generation[serial] = self.login_generation.get(serial, 0) + 1
        self.peers[serial] = peer_ip
        coordinator = self.coordinator(serial)
        coordinator.connected = True
        coordinator.async_update_listeners()
        for future in self._waiters.get(serial, ()):
            if not future.done():
                future.set_result(None)
        if (
            not self.approved(serial)
            and serial not in self.commissioning
            and serial not in self._discovery_tasks
        ):
            self._discovery_tasks[serial] = self.hass.async_create_task(
                self._async_discover_serial(serial, peer_ip),
                name=f"foxess_local_discover_{serial}",
            )

    async def _async_discover_serial(self, serial: str, peer_ip: str) -> None:
        try:
            # Give a follower's mesh declaration time to arrive after login.
            await asyncio.sleep(3)
            if (
                serial in self.peers
                and not self.approved(serial)
                and serial not in self.commissioning
            ):
                await self.hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": SOURCE_INTEGRATION_DISCOVERY},
                    data={"serial": serial, "peer_ip": peer_ip},
                )
        finally:
            self._discovery_tasks.pop(serial, None)

    @callback
    def on_power_limit(self, serial: str, percent: int) -> None:
        coordinator = self.coordinator(serial)
        coordinator.active_power_limit = percent
        coordinator.async_update_listeners()

    @callback
    def on_telemetry(self, serial: str, telemetry: Telemetry) -> None:
        self.coordinator(serial).async_telemetry(telemetry)
        for listener in self.platform_listeners:
            listener()

    @callback
    def on_module_info(self, serial: str, info: dict[str, str]) -> None:
        coordinator = self.coordinator(serial)
        coordinator.module_info = info
        coordinator.async_update_listeners()
        for listener in self.platform_listeners:
            listener()

    @callback
    def on_mesh_role(self, serial: str, role: str, root_serial: str) -> None:
        coordinator = self.coordinator(serial)
        coordinator.mesh_role = role
        coordinator.mesh_root_serial = root_serial
        if (
            role == "follower"
            and self.approved(root_serial)
            and not self.approved(serial)
        ):
            self.hass.config_entries.async_add_subentry(
                self.entry,
                ConfigSubentry(
                    data={"serial": serial, "root_serial": root_serial},
                    subentry_type=INVERTER,
                    title=serial,
                    unique_id=serial,
                ),
            )
        coordinator.async_update_listeners()

    @callback
    def on_disconnect(self, serial: str) -> None:
        self.peers.pop(serial, None)
        coordinator = self.coordinator(serial)
        coordinator.connected = False
        coordinator.fresh = False
        coordinator.cancel_stale_timer()
        coordinator.async_update_listeners()
