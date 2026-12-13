"""Inverter connectivity and fault indicators."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory

from .entity import FoxessEntity, register_platform
from .foxess_core.telemetry import supports_ac_fault_history

PARALLEL_UPDATES = 0


class Connected(FoxessEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        return self.coordinator.connected


class FaultActive(FoxessEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def available(self) -> bool:
        return self.coordinator.fresh

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data
        return data.fault_active if data is not None else None


def _entities(_subentry, coordinator):
    yield Connected(coordinator, "connected")
    if supports_ac_fault_history(coordinator.module_info.get("model", "")):
        yield FaultActive(coordinator, "fault_active")


async def async_setup_entry(_hass, entry, async_add_entities) -> None:
    register_platform(entry, async_add_entities, _entities)
