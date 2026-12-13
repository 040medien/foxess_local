"""Pure frame builders for FoxESS BLE commissioning."""

from dataclasses import dataclass
from ipaddress import IPv4Address

from . import protocol as p

CHAR_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"

# Inverter BLE advertisements use this name prefix followed by the serial.
NAME_PREFIX = "MI_"

# Fixed manufacturer/model signature seen at the head of WiFi-config payloads.
MFG_SIG = b"\x03\xf3\xba\x40"

# Constants observed in the FoxCloud-compatible BLE capture. We mimic exactly.
SELECT_TOKEN = b"\x09"
COMMIT_PAYLOAD = b"\x04"

# High byte of the device field for outgoing 7f7f frames. The reference
# capture uses 0x3a for control frames and 0x3b for the set-credentials frame.
ALT_HIGH_BYTE = 0x3A
SET_CREDS_HIGH_BYTE = 0x3B

# Function bytes (7f7f family).
FN_SCAN = 0xA1
FN_SELECT = 0xAD
FN_SET_CREDS = 0xAE
FN_COMMIT = 0xB1


@dataclass(frozen=True)
class ScannedNetwork:
    """A WiFi network visible to the inverter, as reported in the scan response."""

    ssid: str
    rssi: int


class ProvisioningError(RuntimeError):
    """Raised when BLE provisioning fails (timeout, bad response, etc.)."""


# --- Frame helpers (pure; no BLE) ---------------------------------------------


def derive_device_tail(registration: p.Frame) -> bytes:
    """Return the 3-byte device tail shared between bootstrap and 7f7f frames.

    The M1 sends its registration with a device field ``XX YY ZZ WW``; the
    tail is ``(YY ZZ WW) - 0x71`` interpreted as a 24-bit big-endian number,
    which matches the value the existing :func:`bootstrap_response_device`
    in ``protocol.py`` derives.
    """
    return p.bootstrap_response_device(registration.device, 0)[1:]


def _alt_frame(device: bytes, func: int, payload: bytes) -> bytes:
    return p.make_frame(b"\x7f\x7f", device, func, payload, b"\xf7\xf7")


def _alt_device(tail: bytes, high_byte: int) -> bytes:
    if len(tail) != 3:
        raise ValueError("device tail must be three bytes")
    return bytes([high_byte]) + tail


def make_scan_request(tail: bytes) -> bytes:
    # The reference capture sends payload 0x06 here; treated as an opaque constant.
    return _alt_frame(_alt_device(tail, ALT_HIGH_BYTE), FN_SCAN, b"\x06")


def make_select_network(tail: bytes) -> bytes:
    return _alt_frame(_alt_device(tail, ALT_HIGH_BYTE), FN_SELECT, SELECT_TOKEN)


def make_set_credentials(tail: bytes, ssid: str, passphrase: str) -> bytes:
    ssid_bytes = ssid.encode("utf-8")
    pass_bytes = passphrase.encode("utf-8")
    if not 1 <= len(ssid_bytes) <= 32:
        raise ValueError(f"SSID must be 1..32 bytes, got {len(ssid_bytes)}")
    if not 8 <= len(pass_bytes) <= 63:
        raise ValueError(
            f"WPA passphrase must be 8..63 bytes (WPA2 PSK standard), got {len(pass_bytes)}"
        )
    payload = (
        MFG_SIG
        + bytes([len(ssid_bytes)])
        + ssid_bytes
        + bytes([len(pass_bytes)])
        + pass_bytes
    )
    return _alt_frame(_alt_device(tail, SET_CREDS_HIGH_BYTE), FN_SET_CREDS, payload)


def make_commit(tail: bytes) -> bytes:
    return _alt_frame(_alt_device(tail, ALT_HIGH_BYTE), FN_COMMIT, COMMIT_PAYLOAD)


def parse_scan_response(frame: p.Frame) -> list[ScannedNetwork]:
    """Decode a 7f7f scan-response frame into a list of (ssid, rssi)."""
    if frame.start != b"\x7f\x7f" or frame.func != FN_SCAN:
        raise ValueError(
            f"not a scan response: start={frame.start.hex()} func={frame.func:#04x}"
        )
    body = frame.payload
    if len(body) < 2:
        return []
    count = body[1]
    networks: list[ScannedNetwork] = []
    off = 2
    for _ in range(count):
        if off + 2 > len(body):
            break
        rec_len = body[off]
        if rec_len < 1 or off + 1 + rec_len > len(body):
            break
        rssi_byte = body[off + 1]
        ssid_bytes = body[off + 2 : off + 1 + rec_len]
        rssi = rssi_byte - 256 if rssi_byte > 127 else rssi_byte
        ssid = ssid_bytes.decode("utf-8", errors="replace")
        networks.append(ScannedNetwork(ssid=ssid, rssi=rssi))
        off += 1 + rec_len
    return networks


def make_set_endpoint(tail: bytes, ipv4: str, port: int) -> bytes:
    """Build the function-first endpoint command observed on stock v1.31."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port must be an integer in 1..65535")
    identity = _alt_device(tail, ALT_HIGH_BYTE)
    payload = IPv4Address(ipv4).packed + port.to_bytes(2, "big")
    body = b"\x30" + identity + len(payload).to_bytes(2, "big") + payload
    return b"\x7f\x7f" + body + p.crc16_le(body) + b"\xf7\xf7"
