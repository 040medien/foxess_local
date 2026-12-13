# Spare ESP32-C3 logger v1.31 bench gates

Run on 2026-12-13 using the stock logger application and the bench controller
replay source. The direct Bluetooth probe checked the spare's synthetic serial
during bootstrap before sending any command.

| Gate | Result | Observation |
| --- | --- | --- |
| 1. Change IPv4 | Passed | A listener on a second physical LAN host received all three login messages and a CRC-valid, decodable 251-byte telemetry frame. A fresh application login confirmed restoration to the original listener. |
| 2. Cold boot | Passed | The owner removed power and reconnected it. The spare stopped responding at 13:53:25 and returned to the network at 13:53:41 (Europe/Berlin). The existing Home Assistant listener resumed decoding telemetry at 13:54:21 without another BLE endpoint write. An earlier USB hard-reset run also returned to the alternate IPv4. |
| 3. ESPHome Bluetooth proxy and Wi-Fi ordering | Passed for two sessions | Home Assistant selected the living-room proxy, bootstrapped the logger over GATT, and changed its endpoint to the alternate listener. That listener confirmed a new login and decoded telemetry. Home Assistant then committed Wi-Fi, reconnected over the proxy, submitted the live endpoint, and confirmed a new login there. The earlier single-session direct BLE experiment produced no fresh alternate login after Wi-Fi commit. |
| 4. Unreachable listener and recovery | Partial | The second listener was stopped for 25 seconds. A direct BLE command restored the original endpoint and a fresh application login confirmed recovery. Retry cadence, cloud fallback, and a BLE endpoint read command still need evidence. |

The separate core smoke test used the new Python TLS listener and generated
certificate. It completed stock application login and decoded telemetry from
the same spare.

The v1.31 endpoint probe sends function byte `0x30` immediately after the
`7f7f` marker, then the four-byte identity, length, IPv4, port, CRC, and
`f7f7` trailer. The new core builder follows that wire order. The other
commissioning builders retain their original framing.

Prior physical bench evidence (same-address port-change test and firmware trace)
established the original `0x30` wire framing used here.

An isolated process in the live Home Assistant 2026.12.2 container also
verified Hub setup, listener binding, certificate storage, subentry type
registration, entity registration, and unload. This smoke check used a temporary
directory and a dedicated test port.

## Live Home Assistant bench deployment

FoxESS Local was installed on the live Core 2026.12.2 instance. After a
configuration check and restart, the Hub loaded on TCP 14431. Direct BLE
submitted the new destination to the serial-verified spare. Home Assistant
presented the unknown-serial approval flow. After approval, the spare showed
Connected and reported live AC power and lifetime generation across 21
entities.

The living-room ESPHome presence sensor received an OTA build with active
Bluetooth proxy support. Its normal presence entities reported states in
Home Assistant after the update. The ESPHome API confirmed active GATT
capability. The original proxy scans did not see the spare. The later run detected it through
Home Assistant's Bluetooth scanner and completed commissioning.

The spare reconnected and resumed telemetry after reloading the live FoxESS
Local config entry. Home Assistant's Bluetooth scanner registry also listed
the living-room proxy. Some advertisements arrived without the logger's serial
in the name. The reconfigure flow accepted the observed Bluetooth address and
checked the logger's serial during bootstrap before writing. Keeping the GATT
connection open briefly after the write-without-response allowed the proxy to
send the endpoint before disconnecting.
