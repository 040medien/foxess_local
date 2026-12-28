"""Shared device identity and dynamic platform registration."""

from collections.abc import Callable, Iterable

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo, async_get
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import FoxessConfigEntry
from .const import DOMAIN
from .coordinator import FoxessInverterCoordinator


class FoxessEntity(CoordinatorEntity[FoxessInverterCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: FoxessInverterCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.serial}_{key}"
        self._attr_translation_key = key

    @property
    def device_info(self) -> DeviceInfo:
        coordinator = self.coordinator
        parent = None
        if coordinator.mesh_root_serial:
            parent = async_get(coordinator.hass).async_get_device_by_identifier(
                (DOMAIN, coordinator.mesh_root_serial), coordinator.config_entry_id
            )
        return DeviceInfo(
            identifiers={(DOMAIN, coordinator.serial)},
            manufacturer="FoxESS",
            name=f"FoxESS {coordinator.serial}",
            serial_number=coordinator.serial,
            model=coordinator.module_info.get("model"),
            sw_version=coordinator.module_info.get("firmware"),
            via_device_id=parent.id if parent else None,
        )


@callback
def register_platform(
    entry: FoxessConfigEntry,
    add_entities: AddEntitiesCallback,
    factory: Callable[
        [ConfigSubentry, FoxessInverterCoordinator], Iterable[FoxessEntity]
    ],
) -> None:
    hub = entry.runtime_data
    # Keyed by subentry, so an inverter that is added again starts fresh.
    added: dict[str, set[str]] = {}

    @callback
    def refresh() -> None:
        for subentry_id in added.keys() - entry.subentries.keys():
            del added[subentry_id]
        for subentry in entry.subentries.values():
            coordinator = hub.coordinator(subentry.data["serial"])
            known = added.setdefault(subentry.subentry_id, set())
            entities = [
                entity
                for entity in factory(subentry, coordinator)
                if entity.unique_id not in known
            ]
            if entities:
                known.update(entity.unique_id for entity in entities)
                add_entities(entities, config_subentry_id=subentry.subentry_id)

    hub.platform_listeners.add(refresh)
    entry.async_on_unload(lambda: hub.platform_listeners.discard(refresh))
    refresh()
