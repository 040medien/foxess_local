"""Firmware-gated Active Power Limit control."""

from homeassistant.components.number import NumberEntity
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .entity import FoxessEntity, register_platform
from .foxess_core.local_control import WriteResult, supports_active_power_limit

PARALLEL_UPDATES = 1


class ActivePowerLimit(FoxessEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, hub, coordinator):
        super().__init__(coordinator, "active_power_limit")
        self.hub = hub

    @property
    def available(self) -> bool:
        serial = self.coordinator.serial
        return (
            self.coordinator.connected
            and serial in self.hub.server.control_enabled
            and supports_active_power_limit(
                self.coordinator.module_info.get("model", ""),
                self.coordinator.module_info.get("firmware", ""),
            )
        )

    @property
    def native_value(self) -> int | None:
        return self.coordinator.active_power_limit

    async def async_set_native_value(self, value: float) -> None:
        if not isinstance(value, (int, float)) or not float(value).is_integer():
            raise HomeAssistantError("Power limit must be a whole percentage")
        result = await self.hub.server.async_set_active_power_limit(
            self.coordinator.serial, int(value)
        )
        if result != WriteResult.WRITE_CONFIRMED:
            raise HomeAssistantError(f"FoxESS power limit write: {result}")
        desired = self.hub.server.desired.get(self.coordinator.serial)
        if desired and desired[0] == value:
            self.coordinator.active_power_limit = int(value)
            self.async_write_ha_state()


async def async_setup_entry(_hass, entry, async_add_entities) -> None:
    def entities(subentry, coordinator):
        info = coordinator.module_info
        if subentry.data.get("control") and supports_active_power_limit(
            info.get("model", ""), info.get("firmware", "")
        ):
            yield ActivePowerLimit(entry.runtime_data, coordinator)

    register_platform(entry, async_add_entities, entities)
