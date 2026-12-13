# FoxESS Local Home Assistant Integration — Implementation Plan

**Date:** 2026-12-13  
**Design Spec:** [2026-12-13-foxess-local-ha-integration-design.md](../design/2026-12-13-foxess-local-ha-integration-design.md)  
**Target Repo:** `040medien/foxess_local`  
**Reference Sources:**
- Protocol & Pi gateway: [040medien/foxess_local_gateway](https://github.com/040medien/foxess_local_gateway)
- BLE `0x30` findings & bench probe: [esp32c3-v1.31-gates.md](../bench/esp32c3-v1.31-gates.md)

---

## Execution Strategy & Parallelism

- **Milestone 0** scaffolds the repository and Python/pytest toolchain (`uv` + Python 3.14, with a Python 3.12 protocol test run).
- **Milestone 1** (hardware bench gates on the spare ESP32-C3) and **Milestone 2** (pure-Python `foxess_core/` port + Tier 1/2 tests) can proceed in parallel. Only the final Wi-Fi + `0x30` session ordering and prior-endpoint recovery default in Milestone 3 depend on Bench Gates 3 & 4.
- **Milestone 3** builds the Home Assistant integration layer (`custom_components/foxess_local/`) and Tier 3 pytest suite against Home Assistant Core 2026.11.
- **Milestone 4** validates end-to-end commissioning on the spare ESP32-C3 (direct BLE + ESPHome proxy) and then runs the owner-approved real M1-800-E pilot.
- **Milestone 5** finalizes HACS packaging, CI (`hassfest` + HACS validation), and user documentation.

---

## Milestone 0: Repository & Toolchain Scaffold

**Goal:** Initialize a clean git repository with reproducible Python 3.14 tooling, a Home Assistant 2026.11 integration test environment, and HACS layout.

### Tasks
1. Initialize git in the repository with `.gitignore` (Python caches, `.venv/`, `.storage/`, IDE files).
2. Create `pyproject.toml` managed by `uv` with Python 3.14 as the default in `.python-version`. Keep the pure protocol core compatible with Python 3.12:
   - Runtime deps (mirroring `manifest.json`): `cryptography`, `bleak`, `bleak-retry-connector`.
   - Default dev deps: `pytest`, `pytest-asyncio`, and `ruff`.
   - The `integration` dependency group requires Python 3.14.2 or newer within the 3.14 series and pins Home Assistant Core 2026.11.3. Use project-owned pytest fixtures backed by real Home Assistant Core APIs. The published `pytest-homeassistant-custom-component` 0.13.375 targets Core 2026.10.4 and fails to import against 2026.11.3.
   - `pytest` config (`asyncio_mode = "auto"`, `testpaths = ["tests"]`) and `ruff` lint/format config.
3. Create placeholder `hacs.json`, `LICENSE`, and directory structure:
   - `custom_components/foxess_local/foxess_core/`
   - `tests/foxess_core/`
   - `tests/integration/`
   - `tests/fixtures/` (sanitized 251-byte M1 & Q1 replay frames, placeholder serials only — e.g. `60MLAB000000001`).
4. Run `uv sync --locked --group integration`, then `uv run --locked --group integration pytest`.
5. Run the protocol tests in a separate environment with `UV_PROJECT_ENVIRONMENT=.venv-core312 uv run --locked --python 3.12 pytest tests/foxess_core`.

### Exit Criteria
- The Python 3.14 integration test environment resolves Home Assistant Core 2026.11.3. Pytest passes in that environment, the Python 3.12 protocol test run passes, and Ruff lint and format checks pass.

---

## Milestone 1: Pre-Pilot Bench Verification Gates (Spare ESP32-C3, Firmware v1.31)

[Bench results](../bench/esp32c3-v1.31-gates.md)

**Goal:** Resolve the 4 empirical hardware unknowns on the spare ESP32-C3 before locking in commissioning ordering and recovery UX.

### Gates & Verification Steps
1. **Gate 1 — IPv4 Address Change via `0x30`:**
   - Start a local TLS listener on a different reachable LAN IPv4 address (not just a different port on the same IP).
   - Send `0x30` via `probe-endpoint.py` (or the new `foxess_core.ble_client` CLI helper) with the new 4-byte IPv4 + 2-byte port.
   - **Pass:** Logger drops its prior TLS session, connects to the new IPv4:port, completes `7e7e` bootstrap/login, and pushes decodable frames.
2. **Gate 2 — Cold-Boot Persistence:**
   - Power-cycle the spare ESP32-C3 after Gate 1.
   - **Pass:** Logger boots and reconnects automatically to the `0x30`-configured LAN IPv4:port without another BLE command.
3. **Gate 3 — ESPHome Bluetooth Proxy & Wi-Fi + `0x30` Ordering:**
   - Test `7e7e` bootstrap + `0x30` through an active ESPHome Bluetooth proxy (verifying GATT `0xFF01` notify/write reliability and MTU/timing).
   - Test sending `0x30` followed by `0xAD` (select), `0xAE` (credentials), `0xB1` (commit) in a single BLE session, then power-cycle/observe reconnect.
   - **Pass:** Record whether single-session (`0x30` then `0xAD`/`0xAE`/`0xB1`) persists the endpoint, or whether two-step commissioning (commit Wi-Fi first, reconnect BLE, then send `0x30`) is required.
4. **Gate 4 — Unreachable Listener & Endpoint Recovery:**
   - Shut down the local TLS listener while the spare is pointed at it and observe retry cadence / whether it falls back to FoxCloud.
   - Check whether the logger exposes a BLE read command for its currently configured endpoint before `0x30`.
   - Restore the spare to a known target endpoint over BLE `0x30` and confirm reconnect.
   - **Pass:** Document findings in `docs/bench/esp32c3-v1.31-gates.md` and update any affected defaults in the design spec.

### Exit Criteria
- All 4 gates executed and documented in `docs/bench/esp32c3-v1.31-gates.md`.

---

## Milestone 2: Pure Protocol Core (`custom_components/foxess_local/foxess_core/`)

**Goal:** Port and harden all protocol, telemetry, local-control, BLE, TLS cert, and async server logic with **zero `homeassistant` imports**.

### Modules to Implement
1. **`foxess_core/protocol.py`** (ported from `foxess_local_cloud/protocol.py`):
   - `crc16_le`, `Frame`, `make_frame`, `parse_frame`, `extract_frames` (tighten max frame length to `2304` bytes per design spec), `BootstrapResponder`, `is_registration`, `registration_serial`, module/product info & mesh-role parsers.
2. **`foxess_core/telemetry.py`** (ported from `foxess_local_cloud/telemetry.py`):
   - Frozen `Telemetry` dataclass, M1 & Q1 251-byte decoders, `include_pv34` detection, M1 AC fault table, `supports_ac_fault_history(model)`.
3. **`foxess_core/local_control.py`** (ported from `foxess_local_cloud/local_control.py` + `supports_active_power_limit` from `server.py`):
   - `LocalControl` for `0xCA5A` (`ActivePowerLimit`) writes only (`ACTIVE_POWER_LIMIT_MIN_FIRMWARE = (1, 80)`).
   - `INJECTED_COUNTER_START = 0xF000`, `INJECTED_SESSION_MARKER = 0xAA`, `is_our_frame(frame)` for upstream relay stripping.
   - `WriteResult` enum/dataclass (`WRITE_CONFIRMED`, `WRITE_REJECTED`, `WRITE_TIMEOUT`, `WRITE_NO_CONNECTION`).
4. **`foxess_core/ble_protocol.py`** (ported from `foxess_local_cloud/ble_provision.py` + `probe-endpoint.py`):
   - Pure frame builders/parsers: `derive_device_tail`, `make_scan_request`, `parse_scan_response`, `make_select_network` (`0xAD`), `make_set_credentials` (`0xAE`), `make_commit` (`0xB1`), and **`make_set_endpoint(tail, ipv4, port)` (function-first `0x30`, identity `b"\x3a" + tail`, 6-byte payload `IPv4Address.packed + port.to_bytes(2, "big")`)**.
   - Strict input validation (IPv4 only, port `1..65535`, SSID `1..32` bytes, WPA passphrase `8..63` bytes).
5. **`foxess_core/ble_client.py`**:
   - Async GATT `0xFF01` session driver accepting an already-connected `BleakClient` (so HA can supply `bleak_retry_connector.establish_connection` over local BT or ESPHome proxy).
   - High-level operations: `async_bootstrap()`, `async_scan_wifi()`, `async_set_endpoint(ipv4, port)`, `async_provision_wifi(ssid, passphrase)`, and combined `async_commission_wifi_and_endpoint(...)` honoring Gate 3 ordering.
   - Never logs Wi-Fi passphrases.
6. **`foxess_core/cert.py`**:
   - Pure-Python RSA-2048 self-signed cert generation using `cryptography` (`/C=CN/ST=JiangSu/L=Wuxi/O=FoxESS/CN=monitor`, 10-year validity).
   - `generate_self_signed_cert_pem() -> tuple[str, str]` and `build_server_ssl_context(cert_pem, key_pem) -> ssl.SSLContext` enforcing TLS 1.2 + `FOXESS_CIPHERS` + `OP_CIPHER_SERVER_PREFERENCE` + `X25519` (best-effort).
   - Zero `openssl` CLI subprocesses.
7. **`foxess_core/server.py`** (adapted from `foxess_local_cloud/server.py`, removing MQTT/systemd/firmware-OTA coupling):
   - `FoxessTlsServer` with narrow callback interface (`FoxessServerCallbacks` protocol/dataclass):
     - `on_login(serial, peer_ip)`
     - `on_telemetry(serial, telemetry)`
     - `on_module_info(serial, info)`
     - `on_mesh_role(serial, role, root_serial)`
     - `on_disconnect(serial)`
   - Per-serial session registry: reconnecting serial cleanly closes and replaces prior `Session` to prevent stale `LocalControl` writers.
   - Generation-tracked `ActivePowerLimit` retry-on-reconnect (`set_desired_active_power_limit`, `mark_active_power_limit_applied`, `pending_active_power_limit`) preserved from `foxess_local_cloud`.
   - `async_set_active_power_limit(serial, percent) -> WriteResult`.
   - Per-serial optional FoxCloud relay config (`RelayConfig(enabled, host, port, cert_sha256)`) with pinned `FOXESS_UPSTREAM_CERT_SHA256` verification, backoff reconnect on upstream drop, and `LocalControl.is_our_frame` stripping before forwarding upstream.
   - Expected TLS EOFs (`expected_disconnect_reason`) logged at `DEBUG`.

### Verification (Tier 1 & Tier 2)
- `tests/foxess_core/test_protocol.py`: CRC16, frame extraction, 2304-byte limit, `BootstrapResponder` 3-step handshake.
- `tests/foxess_core/test_telemetry.py`: Byte-exact replay of sanitized 251-byte M1 & Q1 frames (PV1–4, energy totals, operating states, M1 fault FIFO vs Q1 non-fault offsets).
- `tests/foxess_core/test_local_control.py`: `0xCA5A` frame encoding, `0xF000`/`0xAA` marker matching, `is_our_frame`, `supports_active_power_limit` matrix (M1 `1.79` vs `1.80` vs `1.85`, Q1 always `False`).
- `tests/foxess_core/test_ble_protocol.py`: `0x30` IPv4/port framing, `0xA1`/`0xAD`/`0xAE`/`0xB1` framing, validation errors.
- `tests/foxess_core/test_cert.py`: Pure-Python cert generation, subject DN, TLS 1.2 handshake with `FOXESS_CIPHERS`.
- `tests/foxess_core/test_server.py`: Two simultaneous simulated inverters + mesh follower on one `FoxessTlsServer`, rapid reconnect session replacement, malformed-frame isolation, `ActivePowerLimit` write confirmation & retry-on-reconnect, FoxCloud relay with SHA-256 cert pin pass/fail and injected-frame stripping.
- Guardrail test: AST/import check asserting zero `homeassistant` imports anywhere under `foxess_core/`.

### Exit Criteria
- All Tier 1 & Tier 2 tests pass on Python 3.14 and on Python 3.12 using the separate protocol test environment from Milestone 0.

---

## Milestone 3: Home Assistant Integration Layer (`custom_components/foxess_local/`)

**Goal:** Build the HACS integration around the Singleton Hub + Per-Inverter Config Subentries architecture.

### Modules to Implement
1. **`manifest.json` & `const.py`**:
   - `domain: "foxess_local"`, `integration_type: "hub"`, `iot_class: "local_push"`, `config_flow: true`, `bluetooth: [{"local_name": "MI_*"}]`, `dependencies: ["bluetooth_adapters"]`, `requirements: ["bleak-retry-connector>=3.5.0"]` (verify exact HA Core bundled version during implementation).
   - Constants: `DEFAULT_PORT = 14431`, `DEFAULT_STALENESS_SECONDS = 300`, `DEFAULT_TLS_LOGIN_TIMEOUT = 60`, `STORAGE_KEY_TLS = "foxess_local_tls"`, `DEFAULT_FOXCLOUD_FALLBACK_HOST`, config/option keys.
2. **`hub.py` (`FoxessHub`)**:
   - Persists/loads TLS cert & key in `.storage/foxess_local_tls` via `homeassistant.helpers.storage.Store`; self-heals on missing/corrupt data.
   - Owns `FoxessTlsServer` start/stop lifecycle; translates `OSError` (`EADDRINUSE`, permission) into clean `ConfigEntryNotReady` / flow errors.
   - Maintains `coordinators: dict[str, FoxessInverterCoordinator]` keyed by serial.
   - Provides `async_wait_for_login(serial, timeout)` using per-serial `asyncio.Event`s for Stage 2 commissioning verification.
   - Routes `on_telemetry`, `on_module_info`, `on_mesh_role`, `on_disconnect` to coordinators.
   - Handles **mesh followers**: when a follower serial arrives over an approved root inverter's session, auto-creates a linked subentry/device with `via_device = (DOMAIN, root_serial)`.
   - Handles **unknown direct-connecting serials**: fires an owner-approved HA discovery flow (`SOURCE_INTEGRATION_DISCOVERY`) with serial and peer IP instead of auto-creating entities.
   - Syncs per-inverter relay config and `ActivePowerLimit` opt-in from subentry options into `FoxessTlsServer`.
3. **`coordinator.py` (`FoxessInverterCoordinator`)**:
   - Push-driven state container (`DataUpdateCoordinator` without `update_interval`, using `async_set_updated_data`).
   - Tracks `connected`, `last_telemetry`, `last_telemetry_seen`, `module_info`, `mesh_role`, `mesh_root_serial`, `relay_status`, `active_power_limit`.
   - Configurable staleness timer (default 5 min) marks live telemetry sensors unavailable on night-time shutdown while preserving `RestoreEntity` energy totals.
4. **`__init__.py`**:
   - `async_setup_entry` / `async_unload_entry` for the singleton Hub entry; forwards platforms (`sensor`, `binary_sensor`, `number`); registers update listeners for Hub and subentry option changes.
   - Clean teardown of `FoxessTlsServer` and staleness timers on unload.
5. **`config_flow.py`**:
   - **Hub setup step** (auto-invoked on first Bluetooth discovery or manual Add Integration): auto-detects HA's LAN IPv4 (via `homeassistant.components.network`), displays DHCP reservation reminder, confirms port `14431`, validates bindability, and starts `FoxessTlsServer` before any BLE write.
   - **Bluetooth discovery (`async_step_bluetooth`)**: matches `MI_<serial>`, extracts serial, routes to Hub creation if needed, then to inverter commissioning.
   - **Subentry flow (`FoxessInverterSubentryFlowHandler`)**:
     - Mode selection: **Endpoint-only** vs **Wi-Fi + Endpoint**.
     - Wi-Fi scan (`0xA1`) with manual SSID fallback; passphrase kept strictly ephemeral in flow memory.
     - **Stage 1 (BLE)** via `bluetooth.async_ble_device_from_address` + `bleak_retry_connector.establish_connection` -> `foxess_core.ble_client`. On failure, one-click **Retry**.
     - **Stage 2 (TLS Login)** via `hub.async_wait_for_login(serial, 60s)`. On timeout, reports Stage 1 succeeded + Stage 2 timed out with checklist (port `14431`, IPv4, VLAN) and offers **Keep Waiting**, **Edit IP/Port & Resend BLE**, or **Restore Previous Endpoint**.
     - Creates inverter subentry only after matching serial completes TLS login.
   - **Unknown standalone serial discovery step**: prompts owner to approve/ignore unconfigured direct-connecting serials.
   - **Reconfigure flows**:
     - Hub reconfigure (change port / advertised IPv4 with warning that existing inverters must be re-pointed).
     - Per-inverter reconfigure (BLE re-point, Wi-Fi update, or Restore Endpoint).
   - **Per-inverter Options**: toggle FoxCloud relay (upstream host/port) and opt into writable `Active Power Limit`.
6. **Entities (`entity.py`, `sensor.py`, `binary_sensor.py`, `number.py`)**:
   - `FoxessEntity`: `device_info` keyed by `(DOMAIN, serial)`, `manufacturer="FoxESS"`, `serial_number=serial`, `model`/`sw_version` from `module_info`, `via_device_id` to the root inverter for mesh followers; `unique_id = f"{serial}_{key}"`.
   - `sensor.py`:
     - Primary sensors (`measurement`): AC Power/Export/Voltage/Current/Frequency, Total PV Power, PV1–2 Power/Voltage/Current, Inverter Temperature, Operating State.
     - Dynamic PV3 & PV4 sensors added when `telemetry.include_pv34` is true.
     - Energy sensors (`device_class=ENERGY`, `state_class=TOTAL_INCREASING`, `RestoreEntity`): Lifetime Generation, Lifetime Grid Export.
     - Diagnostic sensors (`EntityCategory.DIAGNOSTIC`): Last Fault Code/Message/Timestamp *(M1 only via `supports_ac_fault_history`)*, Mesh Role, Mesh Root Serial, Last Telemetry Seen, Relay Status.
   - `binary_sensor.py`: Connected (TLS session active), Fault Active *(M1 only)*.
   - `number.py`: `Active Power Limit` (`0–100 %`, step `1`, `EntityCategory.CONFIG`), created/enabled only when user opted in **and** `supports_active_power_limit(model, firmware)` is true. Calls `FoxessTlsServer.async_set_active_power_limit`, mapping non-confirmed `WriteResult` to `HomeAssistantError`.
7. **`diagnostics.py`**:
   - Uses `async_redact_data` to redact serials, BLE MAC addresses, LAN IPv4 addresses, and omits TLS private keys completely.
8. **`strings.json` & `translations/en.json`**:
   - Complete UI strings for all config steps, subentries, options, errors, recovery actions, and entity names.

### Verification (Tier 3 — Home Assistant Core 2026.11.3 on Python 3.14)
- `tests/integration/test_config_flow.py`: Hub auto-creation, Bluetooth `MI_*` discovery, Endpoint-only flow, Wi-Fi + Endpoint flow, Stage 1 BLE retry, Stage 2 timeout recovery actions (Keep Waiting, Edit & Resend, Restore), Hub & inverter reconfigure, unknown-serial owner approval, `EADDRINUSE` handling.
- `tests/integration/test_entities.py`: M1 & Q1 entity creation, dynamic PV3/PV4, `unique_id` stability across reload, staleness timeout -> `unavailable`, `RestoreEntity` preservation across restart/night-time, mesh follower auto-attach (`via_device`).
- `tests/integration/test_number.py`: `Active Power Limit` gating (opt-in off, Q1, M1 `< 1.80`, M1 `>= 1.80`), `WRITE_CONFIRMED` state update, `WRITE_REJECTED`/`TIMEOUT`/`NO_CONNECTION` raising `HomeAssistantError`.
- `tests/integration/test_diagnostics.py`: Verify redaction of serials, MACs, LAN IPs, and total absence of TLS private keys and Wi-Fi passphrases.

### Exit Criteria
- All Tier 1, Tier 2, and Tier 3 tests pass (`uv run --locked --group integration pytest`) and `uv run ruff check .` is clean.

---

## Milestone 4: Hardware Bench Integration & Real M1-800-E Pilot

**Goal:** Prove real-world commissioning, daily-driver reliability, control, relay, and recovery before releasing.

### Steps
1. **Spare ESP32-C3 (v1.31) End-to-End in Live HA:**
   - Install `custom_components/foxess_local` into a local Home Assistant dev/test instance.
   - Commission the spare ESP32-C3 via HA UI using (a) direct Bluetooth and (b) an active ESPHome Bluetooth proxy.
   - Verify both Endpoint-only and Wi-Fi + Endpoint flows, HA restart recovery, and Restore Endpoint flow.
2. **Owner-Approved Real M1-800-E Pilot:**
   - Commission the production M1-800-E using Endpoint-only flow.
   - Verify ~90 s push telemetry cadence, Energy Dashboard compatibility across a night-time shutdown/sunrise cycle, `Active Power Limit` write confirmation (`0xCA5A`), optional FoxCloud relay toggle (confirming FoxCloud receives telemetry without seeing injected `0xF000`/`0xAA` frames), and BLE endpoint restore.

### Exit Criteria
- Spare ESP32-C3 and real M1-800-E pass all live checks with zero regressions or unrecovered states.

---

## Milestone 5: HACS Packaging, CI & User Documentation

**Goal:** Make the repository installable via HACS custom repository and ready for HACS Default submission.

### Tasks
1. Finalize `hacs.json` (`name`, `homeassistant` min version, `render_readme: true`) and `manifest.json` (`version`, `documentation`, `issue_tracker`, `codeowners`).
2. Add GitHub Actions workflows:
   - `.github/workflows/tests.yml`: Ruff and Tier 1–3 tests on Python 3.14 with the `integration` group, plus a Python 3.12 job for Tier 1–2.
   - `.github/workflows/validate.yml`: `home-assistant/actions/hassfest` + `hacs/action`.
3. Write `README.md`:
   - Supported models (M1, Q1) and prerequisites (stable HA LAN IPv4 / DHCP reservation, TCP `14431` open for HA OS / Supervised / Container / Core, local Bluetooth or active ESPHome Bluetooth proxy).
   - Step-by-step Endpoint-only and Wi-Fi + Endpoint onboarding guides.
   - `Active Power Limit` opt-in & firmware `>= 1.80` requirement.
   - FoxCloud relay option & security/LAN-only trust model.
   - Troubleshooting & BLE endpoint recovery instructions.

### Exit Criteria
- CI passes (`pytest`, `ruff`, `hassfest`, `hacs/action`) and a clean HACS install works from a fresh HA instance.

---

## Risks & Mitigations

| Risk | Mitigation |
| --- | --- |
| HA Config Subentries API differences across HA Core versions | Pin minimum HA version in `hacs.json` / `manifest.json` using the Core 2026.11 integration test baseline. Verify the supported `ConfigSubentryFlow` API on that release before coding `config_flow.py`. |
| ESPHome Bluetooth proxy GATT timing / packet fragmentation | Validate explicitly in Bench Gate 3; use `bleak_retry_connector.establish_connection` and handle fragmented GATT notifications via `extract_frames` buffer accumulation. |
| `0xB1` Wi-Fi commit clearing `0x30` endpoint | Verified in Bench Gate 3; `ble_client.py` supports both single-session and two-step ordering cleanly. |
| HA Container bridge networking blocking inbound TCP `14431` | Stage 2 TLS timeout UI surfaces actionable Docker/firewall checklist immediately; `README.md` documents exact port mapping (`-p 14431:14431`) and `network_mode: host`. |
