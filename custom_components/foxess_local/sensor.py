"""Live, energy, and diagnostic sensors for FoxESS inverters."""

from datetime import datetime

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)

from .entity import FoxessEntity, register_platform
from .foxess_core.server import RelayStatus
from .foxess_core.telemetry import supports_ac_fault_history

PARALLEL_UPDATES = 0

LIVE = (
    ("r_power_w", SensorDeviceClass.POWER, UnitOfPower.WATT),
    ("export_power_w", SensorDeviceClass.POWER, UnitOfPower.WATT),
    ("r_voltage_v", SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
    ("r_current_a", SensorDeviceClass.CURRENT, UnitOfElectricCurrent.AMPERE),
    ("r_frequency_hz", SensorDeviceClass.FREQUENCY, UnitOfFrequency.HERTZ),
    ("pv_power_w", SensorDeviceClass.POWER, UnitOfPower.WATT),
    (
        "inverter_temperature_c",
        SensorDeviceClass.TEMPERATURE,
        UnitOfTemperature.CELSIUS,
    ),
    ("operating_state", None, None),
)
PV_FIELDS = (
    ("power_w", SensorDeviceClass.POWER, UnitOfPower.WATT),
    ("voltage_v", SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
    ("current_a", SensorDeviceClass.CURRENT, UnitOfElectricCurrent.AMPERE),
)


class LiveSensor(FoxessEntity, SensorEntity):
    def __init__(self, coordinator, key, device_class, unit):
        super().__init__(coordinator, key)
        self.key = key
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        if unit is not None:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def available(self) -> bool:
        return bool(self.coordinator.fresh and self.native_value is not None)

    @property
    def native_value(self):
        return getattr(self.coordinator.data, self.key, None)


class EnergySensor(FoxessEntity, RestoreSensor):
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, key):
        super().__init__(coordinator, key)
        self.key = key
        self.restored = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        previous = await self.async_get_last_sensor_data()
        self.restored = previous.native_value if previous else None

    @property
    def native_value(self):
        return getattr(self.coordinator.data, self.key, self.restored)


class DiagnosticSensor(FoxessEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, key, *, telemetry=False, timestamp=False):
        super().__init__(coordinator, key)
        self.key = key
        self.telemetry = telemetry
        if key == "relay_status":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = [status.value for status in RelayStatus]
        if timestamp:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        source = self.coordinator.data if self.telemetry else self.coordinator
        value = getattr(source, self.key, None)
        if value and self.key == "last_fault_timestamp":
            return datetime.fromisoformat(value)
        return value or (0 if value == 0 else None)


def _entities(_subentry, coordinator):
    for description in LIVE:
        yield LiveSensor(coordinator, *description)
    channels = 4 if coordinator.data and coordinator.data.include_pv34 else 2
    for channel in range(1, channels + 1):
        for suffix, device_class, unit in PV_FIELDS:
            yield LiveSensor(
                coordinator,
                f"pv{channel}_{suffix}",
                device_class,
                unit,
            )
    yield EnergySensor(coordinator, "generation_kwh")
    yield EnergySensor(coordinator, "export_total_kwh")
    yield DiagnosticSensor(coordinator, "mesh_role")
    yield DiagnosticSensor(coordinator, "mesh_root_serial")
    yield DiagnosticSensor(coordinator, "last_telemetry_seen", timestamp=True)
    yield DiagnosticSensor(coordinator, "relay_status")
    if supports_ac_fault_history(coordinator.module_info.get("model", "")):
        yield DiagnosticSensor(coordinator, "last_fault_code", telemetry=True)
        yield DiagnosticSensor(coordinator, "last_fault_message", telemetry=True)
        yield DiagnosticSensor(
            coordinator,
            "last_fault_timestamp",
            telemetry=True,
            timestamp=True,
        )


async def async_setup_entry(_hass, entry, async_add_entities) -> None:
    register_platform(entry, async_add_entities, _entities)
