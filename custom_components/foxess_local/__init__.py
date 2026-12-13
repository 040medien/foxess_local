"""FoxESS Local Home Assistant integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .hub import FoxessHub

PLATFORMS = ["sensor", "binary_sensor", "number"]
type FoxessConfigEntry = ConfigEntry[FoxessHub]


async def async_setup_entry(hass: HomeAssistant, entry: FoxessConfigEntry) -> bool:
    from homeassistant.exceptions import ConfigEntryNotReady
    from homeassistant.helpers import device_registry, entity_registry

    from .const import DOMAIN
    from .hub import FoxessHub

    hub = FoxessHub(hass, entry)
    try:
        await hub.async_start()
    except OSError as error:
        raise ConfigEntryNotReady(
            f"Unable to start FoxESS listener: {error}"
        ) from error
    entry.runtime_data = hub
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await hub.async_stop()
        raise
    # Remove the entity-free placeholder created by earlier versions.
    registry = device_registry.async_get(hass)
    legacy_hub = registry.async_get_device_by_identifier(
        (DOMAIN, "hub"), entry.entry_id
    )
    if legacy_hub and not entity_registry.async_entries_for_device(
        entity_registry.async_get(hass), legacy_hub.id, include_disabled_entities=True
    ):
        registry.async_remove_device(legacy_hub.id)
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: FoxessConfigEntry) -> None:
    entry.runtime_data.async_sync_entries()


async def async_unload_entry(hass: HomeAssistant, entry: FoxessConfigEntry) -> bool:
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_stop()
        return True
    return False
