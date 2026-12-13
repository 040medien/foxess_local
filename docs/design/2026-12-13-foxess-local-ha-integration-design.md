# FoxESS Local Home Assistant Integration Design

**Date:** 2026-12-13  
**Author:** 040medien
**Status:** Draft  

## Problem Statement

Owners of FoxESS M1 and Q1 microinverters who want local Home Assistant telemetry and curtailment (`Active Power Limit`) currently have to deploy a dedicated Raspberry Pi as a Wi-Fi access point and `nftables` MITM gateway (`foxess_local_cloud`), alongside an MQTT broker.

Live bench work on a spare ESP32-C3 running stock FoxESS logger firmware v1.31 proved that the logger accepts a `0x30` BLE command after the standard `7e7e` bootstrap exchange to change its outbound TLS destination to an arbitrary LAN IPv4 address and TCP port. This eliminates the Raspberry Pi AP/MITM hardware and MQTT broker completely.

This design specifies a standalone **HACS custom integration** (`foxess_local`) that runs directly inside Home Assistant as a daily-driver local gateway with full Pi-gateway feature parity:
- **FoxCloud switchers** (inverters already on home Wi-Fi) commission via an **Endpoint-only** BLE flow.
- **Brand-new / uncommissioned inverters** (and users migrating off a Pi AP) commission via a **Wi-Fi + Endpoint** BLE flow without ever needing the FoxCloud mobile app.
- **Full v1 daily-driver parity**: M1/Q1 telemetry, writable M1 `Active Power Limit` (`0xCA5A`, firmware >= `1.80`), optional FoxCloud relay, multi-inverter and mesh-follower support, and reconfigure/recovery flows.

### Success Criteria

1. A user installs `foxess_local` via HACS, selects a discovered `MI_<serial>` logger (via local HA Bluetooth or an active ESPHome Bluetooth proxy), and completes commissioning with BLE submission and the logger's subsequent TLS login verified as distinct stages.
2. M1 and Q1 telemetry entities appear automatically, survive HA and inverter restarts with stable `unique_id`s, and handle night-time inverter shutdowns without corrupting HA Energy Dashboard statistics.
3. Writable `Active Power Limit` (`0xCA5A`) confirms writes on verified M1 firmware >= `1.80` and remains disabled on Q1 or unverified firmware.
4. Optional per-inverter FoxCloud relay forwards traffic with pinned upstream TLS verification (`FOXESS_UPSTREAM_CERT_SHA256`) while stripping locally injected Modbus frames so FoxCloud never sees them.
5. Multiple inverters (including mesh root + follower pairs) operate concurrently on a single shared TLS listener with independent device identities and state.
6. Reconfigure and recovery flows allow changing the HA endpoint or restoring a prior/FoxCloud endpoint over BLE.

## Constraints

- **Numeric IPv4 endpoint**: Firmware v1.31's `0x30` handler accepts a 4-byte IPv4 address and 2-byte big-endian port. Home Assistant must have a stable LAN IPv4 address (DHCP reservation or static IP) reachable on the configured TCP port (default `14431`).
- **Push-only telemetry (~90 s cadence)**: Live data is push-only; Modbus exposes only a boot-time snapshot. Do not add polling loops.
- **Regulatory safety boundary**: Writable local control is strictly limited to `ActivePowerLimit` (`0xCA5A`) on verified M1 firmware >= `1.80`. Grid-code regulatory registers (voltage/frequency protection, reactive power, safety country) must never be exposed.
- **TLS compatibility**: The stock logger requires TLS <= 1.2 (`FOXESS_CIPHERS`) and does not validate the local server certificate. Outbound FoxCloud relay must pin `FOXESS_UPSTREAM_CERT_SHA256`.
- **Self-contained HACS runtime**: Pure Python inside Home Assistant Core (no `openssl` subprocesses, no external daemons, no MQTT broker). Protocol logic must remain HA-independent so it can be unit-tested standalone and extracted to PyPI later if targeting `home-assistant/core`.
- **Target distribution**: HACS custom repository first, structured to meet HACS Default requirements (and cleanly adaptable for future HA Core submission).

### Pre-Pilot Bench Verification Gates (Spare ESP32-C3)

Before commissioning an installed production inverter, four remaining checks from `BLE_ENDPOINT_FINDINGS.md` must pass on the spare ESP32-C3 (stock v1.31):
1. **IPv4 address change**: Move the spare to a different reachable LAN IPv4 address (not only a different port) via `0x30` and observe a fresh TLS login and decoded telemetry.
2. **Cold-boot persistence**: Power-cycle the spare after `0x30` and verify it reconnects to the configured LAN IPv4:port.
3. **ESPHome Bluetooth proxy & Wi-Fi + `0x30` ordering**: Run bootstrap + `0x30` through an active ESPHome Bluetooth proxy, and verify whether `0x30` followed by `0xAD`/`0xAE`/`0xB1` persists in one BLE session or requires two steps.
4. **Unreachable listener & recovery**: Shut down the local listener, observe logger retry/fallback behavior, and verify BLE restoration to a known endpoint.

## Design

### Approach

**Singleton Hub Config Entry + Per-Inverter Subentries with an In-Process Asyncio TLS Listener.**

One singleton `FoxESS Local` Hub Config Entry owns the shared asyncio TLS server (TCP `14431`, advertised LAN IPv4, and persistent self-signed cert in `.storage/`). Each commissioned inverter is a Config Subentry under the Hub storing per-device settings (serial, BLE address, recorded prior endpoint, optional FoxCloud relay toggle, and `Active Power Limit` opt-in).

This approach gives a single clear owner for the shared TCP port and TLS certificate, models mesh root + follower pairs naturally, keeps BLE submission and TLS login verification inside one process, and works across HA OS, Supervised, Container, and Core without requiring a companion Add-on.

### Alternatives Considered

1. **Per-Inverter Config Entries + Ref-Counted Shared TLS Listener** — Rejected because shared listener settings (port, bind IP) have no single owner (changing port on one entry disrupts others), mesh followers lack a natural parent-child config model, and concurrent entry reload/unload ref-counting adds lifecycle complexity.
2. **Companion Home Assistant App (Add-on) + Thin HACS Integration** — Rejected as the primary design because Apps only run on HA OS / Supervised (excluding HA Container and Core users), require a two-repo install, and split BLE commissioning from TLS login verification across an IPC boundary. Retained only as a documented contingency if a target HA runtime cannot expose TCP `14431`.
3. **Separate PyPI Protocol Package from Day One** — Deferred. Porting the protocol modules into a zero-HA-dependency `foxess_core/` subpackage gives faster iteration now while preserving a clean extraction boundary for future HA Core submission.

### Architecture & Module Boundaries

The integration separates pure protocol/transport code (`foxess_core/`, zero `homeassistant` imports) from the thin Home Assistant adapter layer:

```text
custom_components/foxess_local/
├── manifest.json              # HACS / HA metadata, bluetooth: [{"local_name": "MI_*"}]
├── const.py                   # DOMAIN, defaults (port 14431, timeouts, storage keys)
├── __init__.py                # Hub Config Entry setup/unload, listener lifecycle
├── config_flow.py             # Hub setup, BLE discovery, commissioning, reconfigure, subentries
├── hub.py                     # FoxessHub: owns TLS listener, routes events -> coordinators
├── coordinator.py             # Push-driven per-inverter coordinator (no polling)
├── entity.py                  # Base FoxessEntity (device_info, availability, unique_id)
├── sensor.py                  # Telemetry, energy, and diagnostic sensors
├── binary_sensor.py           # TLS connection status & M1 fault active
├── number.py                  # Writable Active Power Limit (0xCA5A, M1 fw >= 1.80)
├── diagnostics.py             # Redacted HA diagnostics
└── foxess_core/               # Pure Python, zero homeassistant imports
    ├── protocol.py            # Ported: 7e7e/7f7f framing, CRC16, BootstrapResponder
    ├── telemetry.py           # Ported: frozen Telemetry dataclass, M1/Q1 decode, fault table
    ├── local_control.py       # Ported: LocalControl Modbus 0xCA5A writer & upstream filter
    ├── ble_protocol.py        # Ported & extended: pure Wi-Fi + 0x30 endpoint frame builders
    ├── ble_client.py          # Async GATT 0xFF01 session driver (accepts any bleak client)
    ├── cert.py                # Pure-Python RSA-2048 self-signed cert via `cryptography`
    └── server.py              # Asyncio TLS server, Session state machine, FoxCloud relay
```

**Core Interface Contracts**
- `FoxessTlsServer` (`foxess_core/server.py`) hides wire framing, `BootstrapResponder` handshakes, TLS 1.2 cipher setup, session replacement on reconnect, and optional FoxCloud relay. It exposes a narrow callback interface to `FoxessHub`:
  - `on_login(serial, peer_ip)`
  - `on_telemetry(serial, telemetry)`
  - `on_module_info(serial, info)`
  - `on_mesh_role(serial, role, root_serial)`
  - `on_disconnect(serial)`
  - `async_set_active_power_limit(serial, percent) -> WriteResult`
- `ble_client.py` takes an already-connected `BleakClient` supplied by HA via `bluetooth.async_ble_device_from_address` + `bleak_retry_connector.establish_connection`, transparently supporting local Bluetooth adapters and active ESPHome Bluetooth proxies.
- `cert.py` generates the `/C=CN/ST=JiangSu/L=Wuxi/O=FoxESS/CN=monitor` RSA-2048 self-signed cert using HA's built-in `cryptography` library and persists it in `.storage/foxess_local_tls` (replacing `openssl` CLI subprocesses).
- `firmware.py` (OTA capture/upload) and `mqtt.py` from `foxess_local_cloud` are intentionally not ported.

### Commissioning, Reconfigure & Recovery Flows

1. **Discovery & Hub Auto-Creation**:
   - `manifest.json` declares `bluetooth: [{"local_name": "MI_*"}]`.
   - On the first discovered inverter, the flow completes a one-time Hub step first (confirming HA's auto-detected LAN IPv4 with a DHCP reservation reminder, and TCP port `14431`), starting `FoxessTlsServer` **before** any BLE write.
   - Subsequent inverters attach directly to the existing Hub as new subentries.
2. **Two Onboarding Modes**:
   - **Endpoint-only (FoxCloud users already on home Wi-Fi)**: BLE connect -> `7e7e` bootstrap & serial match -> send `0x30` (4-byte HA IPv4 + 2-byte port) -> await TLS login on `FoxessHub` for that exact serial (60 s timeout).
   - **Wi-Fi + Endpoint**: BLE bootstrap and serial match, Wi-Fi scan or manual SSID, then select, credentials and commit (`0xAD`, `0xAE`, `0xB1`). Open a fresh BLE session to send `0x30`, then wait for a new TLS login. The [bench run](../bench/esp32c3-v1.31-gates.md) recovered a valid login using this order after the single-session sequence failed to produce a fresh login.
3. **Two-Stage Verification & Failure Recovery**:
   - **Stage 1 (BLE)** and **Stage 2 (TLS login)** are reported separately.
   - Stage 1 failure offers one-click **Retry** (inverters aggressively close idle BLE links).
   - Stage 1 success + Stage 2 timeout clearly reports that BLE submission succeeded but no TLS login arrived at `<HA_IP>:<port>`, lists common causes (Docker/firewall port `14431`, wrong IPv4, isolated VLAN/guest Wi-Fi), and offers **Keep Waiting**, **Edit IP/Port & Resend BLE**, or **Restore Previous Endpoint**.
   - The inverter subentry and entities are created only after the matching serial completes TLS login.
4. **Mesh Followers & Unknown Connections**:
   - **Mesh followers**: Telemetry or mesh-role frames for a follower serial arriving over an approved root inverter's TLS session automatically create a linked device/subentry (`via_device = (DOMAIN, root_serial)`).
   - **Standalone unknown serials**: Direct TCP/TLS connections from unconfigured serials do not auto-create entities; they trigger an owner-approved HA discovery confirmation showing serial and peer IP.
5. **Reconfigure & Options**:
   - **Per-inverter Reconfigure** (BLE): Re-point endpoint, update Wi-Fi credentials, or **Restore Endpoint** (using the recorded prior endpoint or documented FoxCloud fallback IPv4 + `14431`).
   - **Per-inverter Options** (no BLE): Toggle FoxCloud relay (upstream host/port) and opt into writable `Active Power Limit` control.
   - **Hub Reconfigure**: Change listening port or advertised LAN IPv4 (warns that existing inverters will need re-pointing).

### Data Model, Entities & Control / Relay Semantics

- **Device identity**: `(DOMAIN, serial)` with `manufacturer="FoxESS"`, `serial_number=serial`, `model` and `sw_version` from `module_info`/`product_info`, and `via_device_id` pointing to the root inverter for mesh followers.
- **Stable `unique_id`**: `<serial>_<entity_key>` (never derived from IP, MAC, or friendly name).

| Platform | Entities | Details |
| --- | --- | --- |
| **Sensor (Primary)** | AC Power (`W`), AC Export Power (`W`), AC Voltage (`V`), AC Current (`A`), AC Frequency (`Hz`), Total PV Power (`W`), PV1–PV2 Power/Voltage/Current, Inverter Temperature (`°C`), Operating State (`running`/`idle`/`fault`) | `state_class=measurement`; PV3 & PV4 entities created dynamically when `include_pv34` is true (Q1 / 4-string models). |
| **Sensor (Energy)** | Lifetime Generation (`kWh`), Lifetime Grid Export (`kWh`) | `device_class=energy`, `state_class=total_increasing`; uses `RestoreEntity` so night-time shutdowns never cause Energy Dashboard spikes. |
| **Sensor (Diagnostic)** | Last Fault Code, Last Fault Message, Last Fault Timestamp *(M1 only)*; Mesh Role, Mesh Root Serial; Last Telemetry Seen; Relay Status | `entity_category=DIAGNOSTIC`; M1 fault entities gated by `supports_ac_fault_history(model)`. |
| **Binary Sensor** | Connected (TLS session active), Fault Active *(M1 only)* | Tracks live session + `telemetry.fault_active`. |
| **Number (Control)** | Active Power Limit (`0–100 %`, step `1`, `ENTITY_CATEGORY=CONFIG`) | Enabled **only** when user enables *Inverter Control* in options **and** inverter reports an M1 model with firmware `>= 1.80`. |

- **Availability**: Push-driven coordinator with a configurable staleness timeout (default 5 minutes, ~3× the ~90 s cadence). Live power/voltage sensors go `unavailable` after the inverter powers down at night; energy sensors restore last state via `RestoreEntity`. After HA restarts, entities recover automatically on the logger's next TLS login/push.
- **Active Power Limit writes**: `async_set_native_value` calls `FoxessTlsServer.async_set_active_power_limit(serial, percent)` via `LocalControl` (`0xCA5A`). `WRITE_CONFIRMED` updates entity state; `WRITE_REJECTED`, `WRITE_TIMEOUT`, and `WRITE_NO_CONNECTION` raise `HomeAssistantError` with a clear reason.
- **FoxCloud Relay**: Per-inverter opt-in (default off). Pins upstream TLS to `FOXESS_UPSTREAM_CERT_SHA256`, forwards bidirectionally, and strips `LocalControl.is_our_frame` responses before forwarding upstream. Upstream drops reconnect with backoff without interrupting local telemetry decoding.

### Error Handling & Security

- **BLE resilience**: `bleak_retry_connector.establish_connection` with bounded retries and stage-specific UI error messages.
- **Port & network errors**: `EADDRINUSE` and bind errors surface cleanly during Hub setup/reload with actionable guidance; docs cover TCP `14431` exposure for HA OS, Supervised, Container (host vs. bridge), and Core.
- **Session isolation**: Strict CRC16 validation and `2304`-byte max frame length; expected TLS EOFs logged at `DEBUG`; reconnecting serials cleanly close and replace prior sessions to prevent stale `LocalControl` writers.
- **Self-healing TLS cert**: Missing or corrupted `.storage/foxess_local_tls` triggers automatic RSA-2048 regeneration.
- **LAN-only & honest trust model**: Never expose TCP `14431` to the internet; describe serial checks as *device matching* (not cryptographic authentication); gate unknown direct-connecting serials behind owner approval.
- **Credential redaction**: Wi-Fi passphrases exist only ephemerally in memory during BLE commissioning and are never persisted or logged. `diagnostics.py` redacts serials, MACs, LAN IPs, and excludes TLS private keys.

## Testing Strategy

1. **Tier 1 — Pure `foxess_core/` unit & replay tests (`pytest`, no HA)**: CRC16/frame extraction, `BootstrapResponder`, `ble_protocol` (`0x30` + Wi-Fi framing), `LocalControl` injection/stripping, `cryptography` cert generation, and byte-exact replay of captured 251-byte M1 & Q1 telemetry frames (including fault FIFO and 4-string models).
2. **Tier 2 — Async TLS server tests**: Two simultaneous simulated inverters + a mesh follower on one `FoxessTlsServer`, rapid reconnects, malformed-frame isolation, and FoxCloud relay with SHA-256 cert pinning + injected-frame stripping.
3. **Tier 3 — Home Assistant integration tests (`pytest-homeassistant-custom-component`)**: Hub auto-creation, Bluetooth discovery, Endpoint-only and Wi-Fi + Endpoint flows, Stage 1 vs. Stage 2 failure recovery, Reconfigure/Restore, `unique_id` stability across restarts, `RestoreEntity` night-time behavior, M1 >= `1.80` `Active Power Limit` gating, and diagnostics redaction.
4. **Tier 4 — Hardware bench & pilot verification**:
   - Spare ESP32-C3 (v1.31): Complete all 4 pre-pilot bench gates.
   - Owner-approved real M1-800-E pilot: End-to-end commissioning, ~90 s cadence, `Active Power Limit` write confirmation, FoxCloud relay toggle, and endpoint recovery.

## Open Questions

All open design questions are empirical hardware checks on the spare ESP32-C3 (tracked under *Pre-Pilot Bench Verification Gates* above):
1. Does `0x30` + `0xAD`/`0xAE`/`0xB1` work in a single BLE session, or must Wi-Fi be committed before `0x30`?
2. Can the logger's prior endpoint be read over BLE before sending `0x30`, or should recovery rely solely on a documented FoxCloud default IPv4 + `14431` when unknown?
3. When the HA listener is unreachable, does the logger keep retrying the primary endpoint indefinitely or fall back to FoxCloud?

## Out of Scope

- Grid-code regulatory Modbus registers (voltage/frequency protection, reactive power, safety country).
- Writable `Active Power Limit` on Q1 models (pending separate Q1 firmware validation).
- OTA inverter/logger firmware updates (`firmware.py`).
- Automated entity-ID migration from Pi-gateway MQTT topics.
- Companion Home Assistant App (Add-on) packaging (contingency only if a target HA runtime cannot expose TCP `14431`).
- Upstream `home-assistant/core` PR and separate PyPI package publication (deferred until post-HACS Default validation).
