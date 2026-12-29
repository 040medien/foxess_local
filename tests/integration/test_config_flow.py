"""Exercise Bluetooth Wi-Fi provisioning defaults in the config subentry flow."""

from __future__ import annotations

import importlib
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("homeassistant")


def _import_config_flow(monkeypatch: pytest.MonkeyPatch):
    if "homeassistant.components.bluetooth" not in sys.modules:
        monkeypatch.setitem(
            sys.modules,
            "homeassistant.components.bluetooth",
            ModuleType("homeassistant.components.bluetooth"),
        )
    sys.modules.pop("custom_components.foxess_local.config_flow", None)
    return importlib.import_module("custom_components.foxess_local.config_flow")


async def test_empty_inverter_selection_refreshes_bluetooth_devices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_flow = _import_config_flow(monkeypatch)
    devices = []
    monkeypatch.setattr(
        config_flow.bluetooth,
        "async_discovered_service_info",
        lambda hass, *, connectable: devices,
        raising=False,
    )
    flow = config_flow.FoxessInverterSubentryFlowHandler()
    flow._get_entry = lambda: SimpleNamespace(
        runtime_data=SimpleNamespace(approved=lambda serial: False),
        data={config_flow.CONF_HOST: "192.168.10.250", config_flow.CONF_PORT: 14431},
    )
    flow.async_step_mode = AsyncMock()

    assert (await flow.async_step_user())["errors"] == {"base": "no_devices"}
    assert (await flow.async_step_user({}))["errors"] == {"base": "no_devices"}
    flow.async_step_mode.assert_not_awaited()

    serial = "60M28010563R686"
    address = "90:E5:B1:44:05:CE"
    devices.append(SimpleNamespace(name=f"MI_{serial}", address=address))
    result = await flow.async_step_user({})
    assert result["step_id"] == "user"
    selection = {"device": f"{serial}|{address}"}
    assert result["data_schema"](selection) == selection

    await flow.async_step_user(selection)
    assert (flow._serial, flow._address) == (serial, address)
    flow.async_step_mode.assert_awaited_once()


def test_load_wifi_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_flow = _import_config_flow(monkeypatch)
    _load_wifi_secrets = config_flow._load_wifi_secrets

    assert _load_wifi_secrets(str(tmp_path / "missing.yaml")) == {}

    secrets_file = tmp_path / "secrets.yaml"
    secrets_file.write_text("wifi_ssid: MyHomeNet\nwifi_password: supersecret\n")
    assert _load_wifi_secrets(str(secrets_file)) == {
        "ssid": "MyHomeNet",
        "passphrase": "supersecret",
    }

    secrets_file.write_text("wifi_ssid: 12345\nwifi_passphrase: 98765432\n")
    assert _load_wifi_secrets(str(secrets_file)) == {
        "ssid": "12345",
        "passphrase": "98765432",
    }

    secrets_file.write_text("- not-a-mapping\n")
    assert _load_wifi_secrets(str(secrets_file)) == {}

    secrets_file.write_text("wifi_ssid: [unterminated\n")
    assert _load_wifi_secrets(str(secrets_file)) == {}


async def test_wifi_step_prefills_from_secrets_and_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.foxess_local.foxess_core.ble_protocol import ScannedNetwork

    config_flow = _import_config_flow(monkeypatch)

    (tmp_path / "secrets.yaml").write_text(
        "wifi_ssid: SolarWiFi\nwifi_password: secret-passphrase\n"
    )
    hass = HomeAssistant(str(tmp_path))
    try:
        flow = config_flow.FoxessInverterSubentryFlowHandler()
        flow.hass = hass

        fake_session = AsyncMock()
        fake_session.async_scan_wifi.return_value = [
            ScannedNetwork(ssid="SolarWiFi", rssi=-55)
        ]

        @asynccontextmanager
        async def fake_ble():
            yield fake_session

        flow._async_ble = fake_ble
        flow._async_send = AsyncMock(return_value={"type": FlowResultType.CREATE_ENTRY})

        result = await flow.async_step_wifi()
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "wifi"
        assert result["description_placeholders"] == {"networks": "SolarWiFi"}

        suggested = {
            key.schema: key.description.get("suggested_value")
            for key in result["data_schema"].schema
            if isinstance(key.description, dict)
        }
        assert suggested == {"ssid": "SolarWiFi", "passphrase": "secret-passphrase"}
        flow._async_send.assert_not_awaited()

        # Validation error preserves entered values and discovered networks.
        invalid = await flow.async_step_wifi({"ssid": "", "passphrase": "short"})
        assert invalid["type"] == FlowResultType.FORM
        assert invalid["errors"] == {"base": "invalid_credentials"}
        assert invalid["description_placeholders"] == {"networks": "SolarWiFi"}
        flow._async_send.assert_not_awaited()

        # Confirming / editing sends the credentials.
        confirmed = await flow.async_step_wifi(
            {"ssid": "SolarWiFi", "passphrase": "edited-passphrase"}
        )
        assert confirmed["type"] == FlowResultType.CREATE_ENTRY
        flow._async_send.assert_awaited_once_with("SolarWiFi", "edited-passphrase")
    finally:
        await hass.async_stop()


async def test_mode_step_sets_ha_endpoint_or_resets_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from homeassistant.const import CONF_HOST, CONF_PORT
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.foxess_local.foxess_core.server import RelayConfig

    config_flow = _import_config_flow(monkeypatch)
    flow = config_flow.FoxessInverterSubentryFlowHandler()
    flow._host = "192.168.1.10"
    flow._port = 14431

    fake_session = AsyncMock()

    @asynccontextmanager
    async def fake_ble():
        yield fake_session

    flow._async_ble = fake_ble
    flow._async_send = AsyncMock(return_value={"type": FlowResultType.CREATE_ENTRY})

    result = await flow.async_step_mode(
        {
            "mode": "endpoint",
            CONF_HOST: "192.168.1.25",
            CONF_PORT: 14432,
            "reset_factory": False,
        }
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert flow._host == "192.168.1.25"
    assert flow._port == 14432
    flow._async_send.assert_awaited_once_with()

    reset = await flow.async_step_mode(
        {
            "mode": "endpoint",
            CONF_HOST: "192.168.1.25",
            CONF_PORT: 14432,
            "reset_factory": True,
        }
    )
    assert reset["type"] == FlowResultType.ABORT
    assert reset["reason"] == "restore_submitted"
    fake_session.async_set_endpoint.assert_awaited_once_with(
        RelayConfig.host, RelayConfig.port
    )


@pytest.mark.parametrize("logs_in", [True, False])
async def test_wifi_flow_waits_for_login_after_bluetooth_reconnect_fails(
    monkeypatch: pytest.MonkeyPatch, logs_in: bool
) -> None:
    from homeassistant.data_entry_flow import FlowResultType

    config_flow = _import_config_flow(monkeypatch)
    flow = config_flow.FoxessInverterSubentryFlowHandler()
    flow.context = {"source": "user"}
    flow._serial = "60MLAB000000001"
    flow._address = "88:56:A6:7C:36:86"
    flow._host = "192.168.1.10"
    flow._port = 14431
    session = AsyncMock()
    hub = SimpleNamespace(
        commissioning=set(),
        login_generation={flow._serial: 7},
        peers={flow._serial: "192.0.2.2"},
    )
    flow._get_entry = lambda: SimpleNamespace(runtime_data=hub)

    @asynccontextmanager
    async def fake_ble():
        if session.async_provision_wifi.await_count:
            raise config_flow.BleakError("disconnected after Wi-Fi commit")
        yield session

    async def wait_for_login(serial, timeout, *, after):
        assert hub.commissioning == {serial}
        assert after == 7
        if not logs_in:
            raise TimeoutError

    flow._async_ble = fake_ble
    hub.async_wait_for_login = AsyncMock(side_effect=wait_for_login)
    result = await flow._async_send("SolarWiFi", "test-passphrase")
    assert not hub.commissioning
    if logs_in:
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["unique_id"] == flow._serial
        assert result["data"]["peer_ips"] == ["192.0.2.2"]
    else:
        assert result["step_id"] == "retry"
        assert result["errors"] == {"base": "ble_failed"}


async def test_discovery_cannot_approve_during_commissioning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_flow = _import_config_flow(monkeypatch)
    flow = config_flow.FoxessLocalConfigFlow()
    flow._serial = "60MLAB000000001"
    hub = SimpleNamespace(commissioning={flow._serial})
    entry = SimpleNamespace(subentries={}, runtime_data=hub)
    flow._async_current_entries = lambda: [entry]

    result = await flow.async_step_confirm_inverter({"approve": True})

    assert result["reason"] == "inverter_setup_in_progress"


@pytest.mark.parametrize("approve", [True, False])
async def test_changed_address_needs_confirmation(
    monkeypatch: pytest.MonkeyPatch, approve: bool
) -> None:
    config_flow = _import_config_flow(monkeypatch)
    flow = config_flow.FoxessLocalConfigFlow()
    flow.async_set_unique_id = AsyncMock()
    serial = "60MLAB000000001"
    hub = SimpleNamespace(
        commissioning=set(),
        declined_addresses=set(),
        subentry=lambda _: SimpleNamespace(),
        addresses=lambda _: ["192.0.2.2"],
        async_set_address=Mock(),
    )
    flow._async_current_entries = lambda: [SimpleNamespace(runtime_data=hub)]

    form = await flow.async_step_integration_discovery(
        {"serial": serial, "peer_ip": "192.0.2.3", "address_changed": True}
    )
    assert form["step_id"] == "confirm_address"
    assert form["description_placeholders"] == {
        "serial": serial,
        "ip": "192.0.2.3",
        "old_ip": "192.0.2.2",
    }
    hub.async_set_address.assert_not_called()

    result = await flow.async_step_confirm_address({"approve": approve})
    if approve:
        assert result["reason"] == "address_updated"
        hub.async_set_address.assert_called_once_with(serial, "192.0.2.3")
        assert not hub.declined_addresses
    else:
        assert result["reason"] == "address_rejected"
        hub.async_set_address.assert_not_called()
        assert hub.declined_addresses == {"192.0.2.3"}


async def test_discovery_approval_stores_the_shown_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_flow = _import_config_flow(monkeypatch)
    flow = config_flow.FoxessLocalConfigFlow()
    flow._serial, flow._peer_ip = "60MLAB000000001", "192.0.2.2"
    entry = SimpleNamespace(
        subentries={}, runtime_data=SimpleNamespace(commissioning=set())
    )
    flow._async_current_entries = lambda: [entry]
    flow.hass = Mock()

    await flow.async_step_confirm_inverter({"approve": True})

    added = flow.hass.config_entries.async_add_subentry.call_args.args[1]
    assert dict(added.data) == {
        "serial": flow._serial,
        "peer_ips": ["192.0.2.2"],
    }


@pytest.mark.parametrize(
    ("model", "firmware", "supported"),
    [
        ("M1-800-E", "1.79", False),
        ("M1-800-E", "1.80", True),
        ("M1-800-E", "", False),
        ("Q1-2000-E", "1.80", False),
    ],
)
async def test_reconfigure_menu_and_control_availability(
    monkeypatch: pytest.MonkeyPatch, model: str, firmware: str, supported: bool
) -> None:
    from unittest.mock import Mock

    from homeassistant.data_entry_flow import FlowResultType
    from homeassistant.helpers.data_entry_flow import _BaseFlowManagerView

    config_flow = _import_config_flow(monkeypatch)
    flow = config_flow.FoxessInverterSubentryFlowHandler()
    address = "88:56:A6:7C:36:86"
    subentry = SimpleNamespace(data={"serial": "60MLAB000000001", "address": address})
    coordinator = SimpleNamespace(
        module_info={"model": model, "firmware": firmware, "module": "M10200"}
    )
    entry = SimpleNamespace(
        data={"host": "192.168.1.10", "port": 14431},
        runtime_data=SimpleNamespace(coordinator=lambda serial: coordinator),
    )
    flow._get_entry = lambda: entry
    flow._get_reconfigure_subentry = lambda: subentry
    flow.async_update_and_abort = Mock()

    menu = await flow.async_step_reconfigure()
    assert menu["type"] == FlowResultType.MENU
    assert menu["menu_options"] == ["settings", "commission", "restore"]
    assert menu["description_placeholders"] == {"address": address}
    assert (await flow.async_step_commission())["step_id"] == "mode"
    assert (await flow.async_step_restore())["step_id"] == "restore"

    form = await flow.async_step_settings()
    assert form["step_id"] == (
        "settings" if supported else "settings_control_unavailable"
    )
    serialized = _BaseFlowManagerView(None)._prepare_result_json(form)
    control = next(
        field for field in serialized["data_schema"] if field["name"] == "control"
    )
    assert control["selector"] == {"boolean": {"read_only": not supported}}

    settings = {"relay": True, "relay_host": "8.209.116.72", "relay_port": 14431}
    submit = getattr(flow, f"async_step_{form['step_id']}")
    await submit({**settings, "control": True})
    if supported:
        settings["control"] = True
    flow.async_update_and_abort.assert_called_once_with(
        entry, subentry, data_updates=settings
    )
