"""Exercise the Hub against the installed Home Assistant Core."""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address

import pytest

pytest.importorskip("homeassistant")


async def test_hub_login_staleness_and_diagnostics(tmp_path) -> None:
    from homeassistant import config_entries
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import storage

    from custom_components.foxess_local.diagnostics import (
        async_get_config_entry_diagnostics,
    )
    from custom_components.foxess_local.foxess_core.telemetry import decode_telemetry
    from custom_components.foxess_local.hub import FoxessHub

    serial = "60MLAB000000001"
    hass = HomeAssistant(str(tmp_path))
    await storage.get_internal_store_manager(hass).async_initialize()
    entry = config_entries.ConfigEntry(
        domain="foxess_local",
        title="FoxESS Local",
        data={"port": 0, "host": "192.0.2.1"},
        source="user",
        options={},
        version=1,
        minor_version=1,
        unique_id="foxess_local",
        discovery_keys={},
        subentries_data=[
            {
                "data": {"serial": serial, "address": "00:11:22:33:44:55"},
                "title": serial,
                "unique_id": serial,
                "subentry_type": "inverter",
                "subentry_id": "bench",
            },
        ],
    )
    hub = FoxessHub(hass, entry)
    entry.runtime_data = hub
    await hub.async_start()
    try:
        waiter = asyncio.create_task(hub.async_wait_for_login(serial, 1))
        peer = str(IPv4Address("192.0.2.2"))
        hub.on_login(serial, peer)
        await waiter
        hub.on_telemetry(serial, decode_telemetry(bytes(238), serial))
        coordinator = hub.coordinator(serial)
        assert coordinator.connected and coordinator.fresh
        hub.on_disconnect(serial)
        assert not coordinator.connected and not coordinator.fresh
        assert coordinator.data.generation_kwh == 0
        data = str(await async_get_config_entry_diagnostics(hass, entry))
        assert not any(
            secret in data for secret in (serial, "00:11:22:33:44:55", "192.0.2.1")
        )
        assert "PRIVATE KEY" not in data
    finally:
        await hub.async_stop()
        await hass.async_stop()
