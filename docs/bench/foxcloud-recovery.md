# FoxCloud recovery while local telemetry continues

Two isolated connections to the default FoxCloud endpoint passed the integration's certificate pin check. Both used the v1.31 M10300 startup sequence from `tests/fixtures/relay_startup.h` in the sibling foxess-esphome repository. The registration used the spare logger's synthetic lab serial with a recomputed CRC. No production logger, reporter identity, historical telemetry or recorded command response was sent to FoxCloud.

## Isolated experiment

1. Send the recorded 41-, 17- and 14-byte requests in order, waiting for each reply. Check frame CRC, family, response type and payload. Send the two module frames and product frame. Stop at the first cloud read.
2. Repeat on a separate socket while exercising the integration's TLS listener on loopback. Force initial upstream refusal using a bound, non-listening loopback port. Complete local login, then send captured telemetry locally every 100 ms before, during and after the independent cloud login. In this run wait two seconds after the third cloud ACK before sending metadata.

Both sessions received AA, AC and AB replies with the expected payloads. The remaining four header bytes were 6B 29 A3 97 in the first session and 6B 2A 38 E0 in the second. The requests were identical. Both sessions received a fresh 7F 7F 11 request for 28 input registers at 0x277E (01 04 27 7E 00 1C). No request arrived during the two-second pause. This does not establish a minimum metadata requirement.

The second run delivered all 43 simulated reports to the local telemetry callback with one login, the same session object and no disconnects. The probe ran separately from the relay implementation. No live HA changes were made.

## Live M1 validation, 2026-12-22

After a one-time Core restart to load the working tree, wait for both M1s
to report through the normal relay. Reset only the two existing outbound
FoxCloud connections. The temporary output rule matched two packets and
was removed before either retry. Both inbound TLS connections kept the
same endpoints and session IDs. Home Assistant recorder history showed
both local connection sensors continuously on during the outage.

| Logger | Last report before loss (UTC) | Local fallback | Replay acknowledged | First report after recovery | Report interval |
| --- | --- | --- | --- | --- | --- |
| Mesh follower | 08:58:21 | 08:59:19 | 08:59:51 | 08:59:52 | 91 s |
| Mesh root | 08:58:35 | 08:59:20 | 08:59:52 | 09:00:06 | 91 s |

Each session retried after 30 seconds. The follower replayed three startup
announcements and the root four. After each pinned TLS connection and
three acknowledged requests, FoxCloud sent 19 bytes and the logger returned
a 72-byte 0x91 read response within one second. Both relay sensors returned
to connected on fresh reports. The previous report interval was also 91 s.

The live outage fell between scheduled reports. Loopback tests exercise
reports arriving while acknowledgements are outstanding, invalid or missing.
The live test verified protocol traffic and HA history. FoxCloud app display,
the alternate v2.02 registration on physical hardware and recovery during
firmware updates remain unverified.
