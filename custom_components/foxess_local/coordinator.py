"""State and availability for one inverter."""

import logging
from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .foxess_core.server import RelayStatus
from .foxess_core.telemetry import Telemetry

_LOGGER = logging.getLogger(__name__)


class FoxessInverterCoordinator(DataUpdateCoordinator[Telemetry | None]):
    def __init__(
        self,
        hass: HomeAssistant,
        serial: str,
        stale_after: int,
        config_entry: ConfigEntry,
    ) -> None:
        super().__init__(
            hass, _LOGGER, name=f"FoxESS {serial}", config_entry=config_entry
        )
        self.serial = serial
        self.config_entry_id = config_entry.entry_id
        self.stale_after = stale_after
        self.connected = False
        self.fresh = False
        self.last_telemetry_seen: datetime | None = None
        self.module_info: dict[str, str] = {}
        self.mesh_role = ""
        self.mesh_root_serial = ""
        self.active_power_limit: int | None = None
        self.relay_status = RelayStatus.DISABLED
        self._cancel_stale = None

    @callback
    def async_telemetry(self, telemetry: Telemetry) -> None:
        self.last_telemetry_seen = dt_util.utcnow()
        self.fresh = True
        self.cancel_stale_timer()
        self._cancel_stale = async_call_later(
            self.hass, self.stale_after, self._async_expire
        )
        self.async_set_updated_data(telemetry)

    @callback
    def _async_expire(self, _now: datetime) -> None:
        self._cancel_stale = None
        self.fresh = False
        self.async_update_listeners()

    @callback
    def cancel_stale_timer(self) -> None:
        if self._cancel_stale:
            self._cancel_stale()
            self._cancel_stale = None
