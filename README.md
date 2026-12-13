# FoxESS Local

FoxESS Local receives push telemetry from FoxESS M1 and Q1 microinverters in
Home Assistant. It shows AC and PV readings, lifetime energy, and connection
status. Supported M1 inverters also report faults.

FoxESS Local is an independent community project with no affiliation with Fox ESS.

## Supported inverter families

FoxESS Local targets the same Wi-Fi microinverter families as the
[Python gateway](https://github.com/040medien/foxess_local_gateway).

| Family | Models |
| --- | --- |
| Fox ESS M1 | M1-600-E, M1-800-E, M1-1000-E, M1-1200-E |
| Fox ESS Q1 | Q1-1600-E, Q1-2000-E, Q1-2400-E, Q1-2500-E |

The Python gateway has been tested on the M1-800-E and Q1-2000-E. WEG
SIW100G M006/M008/M010/M012 W00 and FHE-MASTER 600/800/1000/1200 are likely
compatible rebrands and still need hardware testing. Hybrid, three-phase,
AIO and EVO families are outside the current support scope.

## Before you start

- Reserve a stable LAN IPv4 address for Home Assistant in your router.
- Allow the inverter to reach Home Assistant over TCP port 14431. With Docker
  bridge networking, publish it with `-p 14431:14431/tcp`. Host networking
  uses the host's address and port directly.
- Have a connectable Bluetooth adapter or active ESPHome Bluetooth proxy near
  the inverter. Check the [bench results](docs/bench/esp32c3-v1.31-gates.md) for
  the combinations tested so far.

## Installation

### Home Assistant Marketplace (recommended)

1. Open **Settings → Marketplace** in Home Assistant (requires Home Assistant 2026.11 or newer).
2. Add `https://github.com/040medien/foxess_local` as a custom repository (category: **Integration**).
3. Install **FoxESS Local** and restart Home Assistant.

### Manual installation

Copy `custom_components/foxess_local` into your Home Assistant `<config>/custom_components/foxess_local` directory and restart Home Assistant.

## Set up an inverter

1. Open **Settings → Devices & services**, select **Add integration**, and add **FoxESS Local**.
2. Confirm Home Assistant's LAN IPv4 address and TCP port.
3. Open the integration, choose **Add inverter**, and select the inverter.
4. Choose **Endpoint only** if the inverter is already on your Wi-Fi. Choose
   **Wi-Fi and endpoint** to enter or confirm a network name and passphrase
   (if `wifi_ssid` and `wifi_password` are defined in `secrets.yaml`, they are
   pre-filled for confirmation). Record the previous endpoint if you know it.
5. Wait for the integration to confirm a new login. Energy totals persist when
   the inverter stops sending readings overnight.

The ESPHome proxy and two-session Wi-Fi commissioning sequence were verified
on the spare v1.31 logger. See the [bench results](docs/bench/esp32c3-v1.31-gates.md).

## Entities

Each approved inverter creates its own device with:

- **Live sensors:** AC power, AC export, AC voltage, AC current, AC frequency,
  total PV power, inverter temperature, operating state, and per-channel PV
  power, voltage, and current (PV1–PV2 on M1, PV1–PV4 on Q1).
- **Energy sensors:** Lifetime generation and lifetime grid export (persisted
  across restarts and overnight shutdowns for the Energy Dashboard).
- **Binary sensors:** Connected (diagnostic) and, on supported M1 models, Fault
  active.
- **Diagnostic sensors:** Mesh role, mesh root serial, last telemetry seen,
  relay status, and (on supported M1 models) last fault code, message, and
  timestamp.
- **Control (opt-in):** Active power limit (`0–100%`) on M1 controller firmware
  1.80 or newer.

## Inverter options and recovery

Open the inverter's reconfigure menu to change its endpoint, restore a known
endpoint, or edit its options. You can enable **Active power limit** on M1
controller firmware 1.80 or newer.

Enable the optional FoxCloud relay to forward logger traffic to the configured
upstream. The relay checks the upstream TLS certificate pin. On the local
side, the logger accepts a self-signed certificate. Keep the listener on a
trusted LAN and avoid exposing it to the internet.

If Bluetooth submission succeeded but the logger has yet to log in, check
the advertised IPv4 address, TCP port, Docker port mapping, and VLAN routing.
You can wait again, edit the address and resend it, or submit the previous
endpoint. When restoring to another listener, check that listener for a new
logger login.

## Diagnostics and support

To report a problem, open an issue on
[GitHub Issues](https://github.com/040medien/foxess_local/issues) and attach the
redacted diagnostics file from **Settings → Devices & services → FoxESS Local →
Download diagnostics**.

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
