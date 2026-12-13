"""Check the real Home Assistant runtime and config subentry API."""

from importlib.metadata import version

import pytest

pytest.importorskip("homeassistant")


async def test_home_assistant_baseline(tmp_path) -> None:
    from homeassistant import config_entries, core

    assert version("homeassistant").split(".")[:2] == ["2026", "11"]
    hass = core.HomeAssistant(str(tmp_path))
    try:
        entries = config_entries.ConfigEntries(hass, {})
        assert isinstance(entries.subentries, config_entries.ConfigSubentryFlowManager)
    finally:
        await hass.async_stop()
