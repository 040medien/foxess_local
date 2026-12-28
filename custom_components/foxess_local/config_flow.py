"""Hub setup, explicit inverter approval, and Bluetooth commissioning."""

import logging
import socket
from contextlib import asynccontextmanager
from ipaddress import IPv4Address

import voluptuous as vol
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth, network
from homeassistant.config_entries import ConfigFlow, ConfigSubentry, ConfigSubentryFlow
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.util.yaml.loader import YamlTypeError, load_yaml_dict

from .const import (
    CONF_PEER_IP,
    DEFAULT_PORT,
    DEFAULT_TLS_LOGIN_TIMEOUT,
    DOMAIN,
    INVERTER,
)
from .foxess_core.ble_client import BleSession
from .foxess_core.ble_protocol import ProvisioningError, make_set_credentials
from .foxess_core.local_control import supports_active_power_limit
from .foxess_core.server import RelayConfig

_LOGGER = logging.getLogger(__name__)


def _ipv4(value: str) -> str:
    try:
        address = IPv4Address(value)
    except ValueError as error:
        raise vol.Invalid("invalid IPv4") from error
    if address.is_unspecified or address.is_loopback or address.is_multicast:
        raise vol.Invalid("invalid LAN IPv4")
    return str(address)


_PORT = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))


def _bindable(port: int) -> None:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))


def _secret_str(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    return text if text else None


def _load_wifi_secrets(path: str) -> dict[str, str]:
    try:
        secrets = load_yaml_dict(path)
    except (OSError, HomeAssistantError, YamlTypeError):
        return {}
    suggested: dict[str, str] = {}
    if (ssid := _secret_str(secrets.get("wifi_ssid"))) is not None:
        suggested["ssid"] = ssid
    passphrase = secrets.get("wifi_password")
    if passphrase is None:
        passphrase = secrets.get("wifi_passphrase")
    if (pw := _secret_str(passphrase)) is not None:
        suggested["passphrase"] = pw
    return suggested


class FoxessLocalConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry):
        return {INVERTER: FoxessInverterSubentryFlowHandler}

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self._async_hub_form(user_input)

    async def async_step_bluetooth(self, discovery_info):
        serial = discovery_info.name.removeprefix("MI_")
        if not serial.isalnum():
            return self.async_abort(reason="invalid_device")
        self.context["title_placeholders"] = {"name": discovery_info.name}
        if self._async_current_entries():
            return self.async_abort(reason="use_inverter_subentry")
        return await self.async_step_user()

    async def async_step_reconfigure(self, user_input=None):
        return await self._async_hub_form(user_input, self._get_reconfigure_entry())

    async def _async_hub_form(self, user_input, entry=None):
        current = entry.data if entry else {}
        errors = {}
        if user_input is not None:
            port = user_input[CONF_PORT]
            try:
                host = _ipv4(user_input[CONF_HOST])
            except vol.Invalid:
                errors[CONF_HOST] = "invalid_ipv4"
            else:
                try:
                    if port != current.get(CONF_PORT):
                        await self.hass.async_add_executor_job(_bindable, port)
                except OSError:
                    errors["base"] = "cannot_bind"
                else:
                    data = {CONF_HOST: host, CONF_PORT: port}
                    if entry:
                        return self.async_update_reload_and_abort(
                            entry, data_updates=data
                        )
                    return self.async_create_entry(title="FoxESS Local", data=data)
        address = str(await network.async_get_source_ip(self.hass, target_ip="8.8.8.8"))
        schema = {
            vol.Required(CONF_HOST, default=current.get(CONF_HOST, address)): str,
            vol.Required(
                CONF_PORT, default=current.get(CONF_PORT, DEFAULT_PORT)
            ): _PORT,
        }
        return self.async_show_form(
            step_id="reconfigure" if entry else "user",
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    async def async_step_integration_discovery(self, discovery_info):
        entries = self._async_current_entries()
        if not entries:
            return self.async_abort(reason="hub_unavailable")
        self._serial = discovery_info["serial"]
        self._peer_ip = discovery_info["peer_ip"]
        if discovery_info.get("address_changed"):
            await self.async_set_unique_id(f"{self._serial}_address")
            return await self.async_step_confirm_address()
        await self.async_set_unique_id(self._serial)
        return await self.async_step_confirm_inverter()

    async def async_step_confirm_address(self, user_input=None):
        entries = self._async_current_entries()
        hub = getattr(entries[0], "runtime_data", None) if entries else None
        if hub is None:
            return self.async_abort(reason="hub_unavailable")
        if self._serial in hub.commissioning:
            return self.async_abort(reason="inverter_setup_in_progress")
        subentry = hub.subentry(self._serial)
        if subentry is None:
            return self.async_abort(reason="inverter_removed")
        if user_input is not None:
            if user_input["approve"]:
                hub.async_set_address(self._serial, self._peer_ip)
                return self.async_abort(reason="address_updated")
            hub.declined_addresses.add((self._serial, self._peer_ip))
            return self.async_abort(reason="address_rejected")
        return self.async_show_form(
            step_id="confirm_address",
            data_schema=vol.Schema({vol.Required("approve", default=True): bool}),
            description_placeholders={
                "serial": self._serial,
                "ip": self._peer_ip,
                "old_ip": subentry.data.get(CONF_PEER_IP) or "—",
            },
        )

    async def async_step_confirm_inverter(self, user_input=None):
        entries = self._async_current_entries()
        if not entries:
            return self.async_abort(reason="hub_unavailable")
        entry = entries[0]
        if any(s.unique_id == self._serial for s in entry.subentries.values()):
            return self.async_abort(reason="inverter_already_configured")
        hub = getattr(entry, "runtime_data", None)
        if hub is not None and self._serial in hub.commissioning:
            return self.async_abort(reason="inverter_setup_in_progress")
        if user_input is not None:
            if user_input["approve"]:
                self.hass.config_entries.async_add_subentry(
                    entry,
                    ConfigSubentry(
                        data={"serial": self._serial, CONF_PEER_IP: self._peer_ip},
                        subentry_type=INVERTER,
                        title=self._serial,
                        unique_id=self._serial,
                    ),
                )
                return self.async_abort(reason="inverter_approved")
            return self.async_abort(reason="inverter_ignored")
        return self.async_show_form(
            step_id="confirm_inverter",
            data_schema=vol.Schema({vol.Required("approve", default=True): bool}),
            description_placeholders={"serial": self._serial, "ip": self._peer_ip},
        )


class FoxessInverterSubentryFlowHandler(ConfigSubentryFlow):
    _subentry = None

    async def async_step_user(self, user_input=None):
        hub = getattr(self._get_entry(), "runtime_data", None)
        if hub is None:
            return self.async_abort(reason="hub_unavailable")
        if user_input and "device" in user_input:
            self._serial, self._address = user_input["device"].split("|", 1)
            if hub.approved(self._serial):
                return self.async_abort(reason="already_configured")
            self._host = self._get_entry().data[CONF_HOST]
            self._port = self._get_entry().data[CONF_PORT]
            return await self.async_step_mode()
        devices = {}
        for info in bluetooth.async_discovered_service_info(
            self.hass, connectable=True
        ):
            name = info.name or ""
            if (
                name.startswith("MI_")
                and name[3:].isalnum()
                and not hub.approved(name[3:])
            ):
                devices[f"{name[3:]}|{info.address}"] = name
        if not devices:
            return self.async_show_form(step_id="user", errors={"base": "no_devices"})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("device"): vol.In(devices)}),
        )

    async def async_step_mode(self, user_input=None):
        errors = {}
        if user_input:
            self._mode = user_input["mode"]
            if user_input.get("reset_factory"):
                try:
                    async with self._async_ble() as session:
                        await session.async_set_endpoint(
                            RelayConfig.host, RelayConfig.port
                        )
                except (BleakError, ProvisioningError, TimeoutError, OSError):
                    errors["base"] = "ble_failed"
                else:
                    return self.async_abort(reason="restore_submitted")
            else:
                try:
                    self._host = _ipv4(user_input[CONF_HOST])
                except vol.Invalid:
                    errors[CONF_HOST] = "invalid_ipv4"
                else:
                    self._port = user_input[CONF_PORT]
                    if self._mode == "wifi":
                        return await self.async_step_wifi()
                    return await self._async_send()
        return self.async_show_form(
            step_id="mode",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("mode", default="wifi"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["endpoint", "wifi"],
                            translation_key="commissioning_mode",
                        )
                    ),
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Required(CONF_PORT, default=self._port): _PORT,
                    vol.Optional("reset_factory", default=False): bool,
                }
            ),
        )

    @asynccontextmanager
    async def _async_ble(self):
        device = (
            bluetooth.async_ble_device_from_address(
                self.hass, self._address, connectable=True
            )
            if self._address
            else None
        )
        if device is None:
            raise ProvisioningError("logger is not connectable")
        client = await establish_connection(
            BleakClientWithServiceCache, device, self._serial, max_attempts=2
        )
        try:
            async with BleSession(client, self._serial) as session:
                await session.async_bootstrap()
                yield session
        finally:
            if client.is_connected:
                await client.disconnect()

    async def async_step_wifi(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                make_set_credentials(
                    b"\0\0\0", user_input["ssid"], user_input["passphrase"]
                )
            except ValueError:
                errors["base"] = "invalid_credentials"
            else:
                return await self._async_send(
                    user_input["ssid"], user_input["passphrase"]
                )
        if user_input is None:
            self._networks = ""
            try:
                async with self._async_ble() as session:
                    self._networks = ", ".join(
                        item.ssid for item in await session.async_scan_wifi()
                    )
            except (BleakError, ProvisioningError, TimeoutError, OSError):
                pass
            suggested = await self.hass.async_add_executor_job(
                _load_wifi_secrets, self.hass.config.path("secrets.yaml")
            )
        else:
            suggested = user_input
        schema = vol.Schema(
            {
                vol.Required("ssid"): str,
                vol.Required("passphrase"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="wifi",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            description_placeholders={"networks": getattr(self, "_networks", "")},
            errors=errors,
        )

    async def _async_send(self, ssid=None, passphrase=None):
        hub = self._get_entry().runtime_data
        hub.commissioning.add(self._serial)
        self._after_login = hub.login_generation.get(self._serial, 0)
        write_started = False
        step = "Wi-Fi setup" if ssid is not None else "endpoint setup"
        try:
            async with self._async_ble() as session:
                write_started = True
                if ssid is not None:
                    await session.async_provision_wifi(ssid, passphrase)
                else:
                    await session.async_set_endpoint(self._host, self._port)
            if (
                ssid is not None
                and hub.login_generation.get(self._serial, 0) <= self._after_login
            ):
                step = "endpoint setup after Wi-Fi"
                async with self._async_ble() as session:
                    await session.async_set_endpoint(self._host, self._port)
        except (BleakError, ProvisioningError, TimeoutError, OSError) as err:
            _LOGGER.debug(
                "Bluetooth %s for %s ended with %s",
                step,
                self._serial,
                type(err).__name__,
            )
            # A write can take effect even if the inverter drops Bluetooth
            # during the write, teardown, or subsequent reconnect.
            if write_started:
                return await self._async_wait(ble_failed=True)
            hub.commissioning.discard(self._serial)
            return self.async_show_form(step_id="retry", errors={"base": "ble_failed"})
        return await self._async_wait()

    async def async_step_retry(self, user_input=None):
        if self._mode == "wifi":
            return await self.async_step_wifi()
        return await self._async_send()

    async def _async_wait(self, *, ble_failed=False):
        hub = self._get_entry().runtime_data
        hub.commissioning.add(self._serial)
        try:
            await hub.async_wait_for_login(
                self._serial, DEFAULT_TLS_LOGIN_TIMEOUT, after=self._after_login
            )
        except TimeoutError:
            if ble_failed:
                return self.async_show_form(
                    step_id="retry", errors={"base": "ble_failed"}
                )
            return await self.async_step_recover()
        finally:
            hub.commissioning.discard(self._serial)
        data = {"serial": self._serial, "address": self._address}
        if peer_ip := hub.peers.get(self._serial):
            data[CONF_PEER_IP] = peer_ip
        if self._subentry is not None:
            return self.async_update_and_abort(
                self._get_entry(), self._subentry, data_updates=data
            )
        return self.async_create_entry(
            title=self._serial, data=data, unique_id=self._serial
        )

    async def async_step_recover(self, user_input=None):
        if user_input:
            action = user_input["action"]
            if action == "wait":
                return await self._async_wait()
            if action == "edit":
                return await self.async_step_edit_endpoint()
            return await self.async_step_restore()
        actions = ["wait", "edit", "restore"]
        return self.async_show_form(
            step_id="recover",
            data_schema=vol.Schema(
                {
                    vol.Required("action"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=actions,
                            translation_key="recovery_action",
                        )
                    )
                }
            ),
            description_placeholders={"host": self._host, "port": str(self._port)},
        )

    async def async_step_edit_endpoint(self, user_input=None):
        errors = {}
        if user_input:
            try:
                self._host = _ipv4(user_input[CONF_HOST])
            except vol.Invalid:
                errors[CONF_HOST] = "invalid_ipv4"
            else:
                self._port = user_input[CONF_PORT]
                self._mode = "endpoint"
                return await self._async_send()
        return self.async_show_form(
            step_id="edit_endpoint",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Required(CONF_PORT, default=self._port): _PORT,
                }
            ),
        )

    async def async_step_restore(self, user_input=None):
        errors = {}
        if user_input:
            try:
                host = _ipv4(user_input[CONF_HOST])
                async with self._async_ble() as session:
                    await session.async_set_endpoint(host, user_input[CONF_PORT])
            except vol.Invalid:
                errors[CONF_HOST] = "invalid_ipv4"
            except (BleakError, ProvisioningError, TimeoutError, OSError):
                errors["base"] = "ble_failed"
            else:
                return self.async_abort(reason="restore_submitted")
        return self.async_show_form(
            step_id="restore",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=RelayConfig.host): str,
                    vol.Required(CONF_PORT, default=RelayConfig.port): _PORT,
                }
            ),
        )

    async def async_step_reconfigure(self, user_input=None):
        if getattr(self._get_entry(), "runtime_data", None) is None:
            return self.async_abort(reason="hub_unavailable")
        self._subentry = self._get_reconfigure_subentry()
        data = self._subentry.data
        self._serial = data["serial"]
        self._address = data.get("address") or next(
            (
                info.address
                for info in bluetooth.async_discovered_service_info(
                    self.hass, connectable=True
                )
                if info.name == f"MI_{self._serial}"
            ),
            None,
        )
        self._host = self._get_entry().data[CONF_HOST]
        self._port = self._get_entry().data[CONF_PORT]
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["settings", "commission", "restore"],
            description_placeholders={"address": self._address or "—"},
        )

    async def async_step_commission(self, user_input=None):
        return await self.async_step_mode()

    async def async_step_settings(self, user_input=None):
        entry = self._get_entry()
        data = self._subentry.data
        info = entry.runtime_data.coordinator(self._serial).module_info
        control_supported = supports_active_power_limit(
            info.get("model", ""), info.get("firmware", "")
        )
        if user_input is not None:
            updates = dict(user_input)
            if not control_supported:
                updates.pop("control", None)
            return self.async_update_and_abort(
                entry, self._subentry, data_updates=updates
            )
        return self.async_show_form(
            step_id="settings" if control_supported else "settings_control_unavailable",
            data_schema=vol.Schema(
                {
                    vol.Required("relay", default=data.get("relay", False)): bool,
                    vol.Required(
                        "relay_host", default=data.get("relay_host", RelayConfig.host)
                    ): str,
                    vol.Required(
                        "relay_port", default=data.get("relay_port", RelayConfig.port)
                    ): _PORT,
                    vol.Optional(
                        "control",
                        default=control_supported and data.get("control", False),
                    ): selector.BooleanSelector({"read_only": not control_supported}),
                }
            ),
        )

    async def async_step_settings_control_unavailable(self, user_input=None):
        if user_input is not None:
            user_input = {
                key: value for key, value in user_input.items() if key != "control"
            }
        return await self.async_step_settings(user_input)
