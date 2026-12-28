"""Exercise inverter address checks and re-adding with real config subentries."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("homeassistant")

ROOT, FOLLOWER = "60MLAB000000001", "60MLAB000000002"
HOME, MOVED, OTHER = "192.0.2.2", "192.0.2.3", "192.0.2.66"


def _subentry(serial: str, **data):
    from homeassistant.config_entries import ConfigSubentry

    return ConfigSubentry(
        data={"serial": serial, **data},
        subentry_type="inverter",
        title=serial,
        unique_id=serial,
    )


@asynccontextmanager
async def _hub(tmp_path, *subentries):
    from homeassistant import config_entries
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import device_registry, entity_registry, storage

    from custom_components.foxess_local import _async_entry_updated
    from custom_components.foxess_local.hub import FoxessHub

    hass = HomeAssistant(str(tmp_path))
    await storage.get_internal_store_manager(hass).async_initialize()
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    device_registry.async_setup(hass)
    # The entity registry waits for the other two.
    await asyncio.gather(
        hass.config_entries.async_initialize(),
        device_registry.async_load(hass, load_empty=True),
        entity_registry.async_load(hass, load_empty=True),
    )
    hass.config_entries.flow.async_init = AsyncMock()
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
        subentries_data=[],
    )
    hass.config_entries._entries[entry.entry_id] = entry
    for subentry in subentries:
        hass.config_entries.async_add_subentry(entry, subentry)
    hub = FoxessHub(hass, entry)
    entry.runtime_data = hub
    entry.add_update_listener(_async_entry_updated)
    await hub.async_start()
    try:
        yield hass, entry, hub
    finally:
        await hub.async_stop()
        await hass.async_stop(force=True)


def _address(hub, serial):
    return hub.subentry(serial).data.get("peer_ip")


async def test_other_address_is_rejected_until_confirmed(tmp_path) -> None:
    async with _hub(tmp_path, _subentry(ROOT, peer_ip=HOME)) as (hass, _, hub):
        assert hub.accept_peer(ROOT, HOME)
        assert not hub.accept_peer(ROOT, MOVED)
        await hass.async_block_till_done()
        init = hass.config_entries.flow.async_init
        assert init.await_args.kwargs["data"] == {
            "serial": ROOT,
            "peer_ip": MOVED,
            "address_changed": True,
        }

        # Confirming the new address also drops a session from the old one.
        old = Mock(peer_ip=HOME)
        hub.server.sessions[ROOT] = old
        hub.async_set_address(ROOT, MOVED)
        await hass.async_block_till_done()
        old.close.assert_called_once()
        assert hub.accept_peer(ROOT, MOVED)
        assert not hub.accept_peer(ROOT, HOME)


async def test_declined_address_is_not_asked_again(tmp_path) -> None:
    async with _hub(tmp_path, _subentry(ROOT, peer_ip=HOME)) as (hass, _, hub):
        hub.declined_addresses.add((ROOT, OTHER))
        assert not hub.accept_peer(ROOT, OTHER)
        await hass.async_block_till_done()
        hass.config_entries.flow.async_init.assert_not_awaited()


async def test_existing_entry_stores_first_login_address(tmp_path) -> None:
    async with _hub(tmp_path, _subentry(ROOT, relay=False)) as (_, _, hub):
        assert hub.accept_peer(ROOT, HOME)
        hub.on_login(ROOT, HOME)
        assert _address(hub, ROOT) == HOME
        assert hub.subentry(ROOT).data["relay"] is False
        assert not hub.accept_peer(ROOT, OTHER)


async def test_bluetooth_setup_can_change_address(tmp_path) -> None:
    async with _hub(tmp_path, _subentry(ROOT, peer_ip=HOME)) as (_, _, hub):
        hub.commissioning.add(ROOT)
        assert hub.accept_peer(ROOT, MOVED)
        hub.on_login(ROOT, MOVED)
        hub.commissioning.discard(ROOT)
        assert _address(hub, ROOT) == MOVED


async def test_approval_during_login_keeps_approved_address(tmp_path) -> None:
    async with _hub(tmp_path) as (hass, entry, hub):
        session = Mock(peer_ip=OTHER)
        assert hub.accept_peer(ROOT, OTHER)
        hub.server.sessions[ROOT] = session
        hub.coordinator(ROOT).data = object()
        hass.config_entries.async_add_subentry(entry, _subentry(ROOT, peer_ip=HOME))
        hub.on_login(ROOT, OTHER)
        await hass.async_block_till_done()
        session.close.assert_called()
        assert _address(hub, ROOT) == HOME
        assert not hub.coordinator(ROOT).connected
        assert hub.coordinator(ROOT).data is None


async def test_follower_needs_root_address(tmp_path) -> None:
    async with _hub(tmp_path, _subentry(ROOT, peer_ip=HOME)) as (hass, _, hub):
        hub.server.sessions[FOLLOWER] = Mock(peer_ip=OTHER)
        hub.on_mesh_role(FOLLOWER, "follower", ROOT)
        assert not hub.approved(FOLLOWER)

        hub.server.sessions[FOLLOWER] = Mock(peer_ip=HOME)
        hub.on_mesh_role(FOLLOWER, "follower", ROOT)
        assert _address(hub, FOLLOWER) == HOME

        # The follower moves with its root, but nowhere else.
        assert not hub.accept_peer(FOLLOWER, MOVED)
        hub.async_set_address(ROOT, MOVED)
        assert hub.accept_peer(FOLLOWER, MOVED)
        assert not hub.accept_peer(FOLLOWER, OTHER)
        await hass.async_block_till_done()


async def test_readded_inverter_gets_entities(tmp_path) -> None:
    from custom_components.foxess_local.entity import register_platform

    first = _subentry(ROOT, peer_ip=HOME)
    async with _hub(tmp_path, first) as (hass, entry, hub):
        add = Mock()
        register_platform(
            entry, add, lambda *_: [SimpleNamespace(unique_id=f"{ROOT}_power")]
        )
        hub.async_sync_entries()
        add.assert_called_once()

        hass.config_entries.async_remove_subentry(entry, first.subentry_id)
        again = _subentry(ROOT, peer_ip=HOME)
        hass.config_entries.async_add_subentry(entry, again)
        await hass.async_block_till_done()
        assert add.call_count == 2
        assert add.call_args.kwargs == {"config_subentry_id": again.subentry_id}
