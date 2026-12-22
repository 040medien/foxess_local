"""Export only the diagnostics needed to troubleshoot FoxESS Local."""

from homeassistant.components.diagnostics import async_redact_data

from . import FoxessConfigEntry

REDACT = {
    "serial",
    "root_serial",
    "address",
    "host",
    "relay_host",
    "prior_host",
    "peer_ip",
}


async def async_get_config_entry_diagnostics(_hass, entry: FoxessConfigEntry) -> dict:
    hub = entry.runtime_data
    return async_redact_data(
        {
            "hub": {"host": entry.data.get("host"), "port": entry.data.get("port")},
            "inverters": [
                {
                    "serial": item.data["serial"],
                    "address": item.data.get("address"),
                    "prior_host": item.data.get("prior_host"),
                    "relay_host": item.data.get("relay_host"),
                    "root_serial": item.data.get("root_serial"),
                    "peer_ip": hub.peers.get(item.data["serial"]),
                    "relay_status": hub.coordinator(item.data["serial"]).relay_status,
                    "connected": hub.coordinator(item.data["serial"]).connected,
                }
                for item in entry.subentries.values()
            ],
        },
        REDACT,
    )
