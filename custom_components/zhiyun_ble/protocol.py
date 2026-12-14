"""Zhiyun BLE wire protocol — pure, side-effect-free.

Decoded from Bluetooth sniff of the official Zyvega iOS app. Covers
Molus / FIVERAY / CINEPEER COB lights built on the PL1xx mesh firmware.

Frame layout (all multi-byte fields little-endian):

    +--------+--------+----------+----------+----------+----------+--------+
    | magic  | length | direction|   seq    | command  | payload  |  crc   |
    | 24 3C  |   u16  |   u16    |   u16    |   u16    |   bytes  |  u16   |
    +--------+--------+----------+----------+----------+----------+--------+

`length` = size of (direction + seq + command + payload), excluding CRC.
`crc` = CRC-16/XMODEM over (direction + seq + command + payload).
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Final

# --- Service / characteristic UUIDs ------------------------------------------------

SERVICE_UUID: Final = "0000fee9-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID: Final = "d44bc439-abfd-45a2-b575-925416129600"
NOTIFY_CHAR_UUID: Final = "d44bc439-abfd-45a2-b575-925416129601"

# --- Frame constants ---------------------------------------------------------------

_MAGIC_HEADER: Final = b"\x24\x3c"
_DIRECTION_REQUEST: Final = b"\x00\x01"
_SUBCMD_CONTROL: Final = b"\x03\x80"
_HEADER_LEN: Final = 4  # magic (2) + length (2)
_FRAME_OVERHEAD: Final = _HEADER_LEN + 2  # + crc


class Command(IntEnum):
    SET_BRIGHTNESS = 0x1001
    SET_COLOR_TEMP = 0x1002
    POWER_STATE = 0x1008
    QUERY_BRIGHTNESS = 0x1009
    READ_DEVICE_STATE = 0x0006
    GET_DEVICE_INFO = 0x2005
    GET_DEVICE_NAME = 0x2003
    GET_FIRMWARE = 0x8001
    SET_HSI = 0x100A
    SET_BRIGHTNESS_MODE = 0x100B


# --- Value ranges ------------------------------------------------------------------

BRIGHTNESS_MIN: Final[float] = 0.0
BRIGHTNESS_MAX: Final[float] = 100.0
COLOR_TEMP_MIN_KELVIN: Final[int] = 2700
COLOR_TEMP_MAX_KELVIN: Final[int] = 6500


# --- Device catalogue --------------------------------------------------------------

MODEL_NAMES: Final[dict[str, str]] = {
    "PL103": "MOLUS G60", "PL105": "MOLUS X100", "PL107": "MOLUS G100",
    "PL109": "MOLUS G200", "PLG105": "MOLUS G300", "PLG106": "MOLUS G200D",
    "PLB101": "MOLUS B100D", "PLB102": "MOLUS Z1", "PLB103": "MOLUS B200D",
    "PLB104": "MOLUS Z2", "PLB105": "MOLUS B300D", "PLB106": "MOLUS Z3",
    "PLB107": "MOLUS B500D", "PLB108": "MOLUS Z5",
    "PL0102": "MOLUS B100", "PL0104": "MOLUS B200",
    "PL0106": "MOLUS B300", "PL0108": "MOLUS B500",
    "PLX104": "MOLUS X60RGB", "PLX105": "MOLUS X60",
    "PLX110": "MOLUS X100RGB", "PLX113": "MOLUS X200RGB", "PLX114": "MOLUS X200",
    "PLM103": "FIVERAY M20C", "PLM110": "FIVERAY M60 Ultra",
    "PL113": "CINEPEER C100", "PLX108": "CINEPEER CX50", "PLX109": "CINEPEER CX50RGB",
}

# Sorted longest-first so PL0102 wins over PL010 hypothetically, and PLG105 over PL105 etc.
_PREFIXES_LONGEST_FIRST: Final[tuple[str, ...]] = tuple(
    sorted(MODEL_NAMES.keys(), key=len, reverse=True)
)


_GENERIC_PREFIXES: Final[tuple[str, ...]] = ("PL0", "PL1", "PLB", "PLG", "PLM", "PLX")


def resolve_model(advertised_name: str | None) -> tuple[str | None, str | None]:
    """Return `(model_code, friendly_name)` or `(None, None)` for unsupported names."""
    if not advertised_name:
        return None, None
    # Some models advertise without the "PL" prefix (e.g. "X104_EE1C" = PLX104).
    candidates = [advertised_name]
    if not advertised_name.startswith("PL"):
        candidates.append("PL" + advertised_name)
    for candidate in candidates:
        for prefix in _PREFIXES_LONGEST_FIRST:
            if candidate.startswith(prefix):
                return prefix, MODEL_NAMES[prefix]
    if not advertised_name.startswith("PL") and re.match(r"^[0BGMX]\d{3}_", advertised_name):
        advertised_name = "PL" + advertised_name
    # Unknown model with a Zhiyun-style name (e.g. G60RGB): accept it generically.
    if advertised_name.startswith(_GENERIC_PREFIXES):
        code = advertised_name.split("_")[0].split(" ")[0]
        return code, f"Zhiyun {code}"
    return None, None


def resolve_model_any(*names: str | None) -> tuple[str | None, str | None]:
    """Resolve from advertised names or from an entry title like 'MOLUS X60RGB (AA:BB...)'."""
    for name in names:
        code, friendly = resolve_model(name)
        if code is not None:
            return code, friendly
    for name in names:
        if not name:
            continue
        for code, friendly in sorted(MODEL_NAMES.items(), key=lambda kv: -len(kv[1])):
            if name == friendly or name.startswith(friendly + " "):
                return code, friendly
    return None, None


def is_supported_name(advertised_name: str | None) -> bool:
    code, _ = resolve_model(advertised_name)
    return code is not None


# --- Exceptions --------------------------------------------------------------------

class ProtocolError(ValueError):
    """Raised when a frame cannot be decoded."""


# --- CRC ---------------------------------------------------------------------------

def crc16_xmodem(data: bytes) -> int:
    """CRC-16/XMODEM — poly 0x1021, init 0x0000, no reflection, no xor-out."""
    crc = 0x0000
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


# --- Frame encoding ----------------------------------------------------------------

def build_packet(command: Command | int, payload: bytes, sequence: int) -> bytes:
    body = (
        _DIRECTION_REQUEST
        + struct.pack("<H", sequence & 0xFFFF)
        + struct.pack("<H", int(command))
        + payload
    )
    return (
        _MAGIC_HEADER
        + struct.pack("<H", len(body))
        + body
        + struct.pack("<H", crc16_xmodem(body))
    )


def encode_power(on: bool) -> bytes:
    return _SUBCMD_CONTROL + bytes([0x01, 0x01 if on else 0x00])


def encode_brightness(value: float) -> bytes:
    return _SUBCMD_CONTROL + b"\x01" + struct.pack("<f", float(value))


def encode_color_temp(kelvin: int) -> bytes:
    return _SUBCMD_CONTROL + b"\x01" + struct.pack("<H", int(kelvin))


def encode_hsi(hue: float, saturation: float, intensity: float) -> bytes:
    """HSI payload: hue f32 (0-360), saturation f32 (0-100), intensity u16 (0-100).

    Field layout from libzylink.so analysis (zyvega project); value units are
    not hardware-verified yet.
    """
    return (
        _SUBCMD_CONTROL
        + b"\x01"
        + struct.pack("<ffH", float(hue), float(saturation), int(round(intensity)))
    )


# Light modes for 0x100B (DeviceModeValue in libzylink.so).
MODE_CCT: Final = 1
MODE_RGB: Final = 2
MODE_HSI: Final = 3


def encode_brightness_mode(brightness: float, mode: int) -> bytes:
    """0x100B payload: brightness f32 + mode s8 (switches CCT/RGB/HSI mode)."""
    return _SUBCMD_CONTROL + b"\x01" + struct.pack("<fb", float(brightness), int(mode))


def encode_hsi_query() -> bytes:
    return _SUBCMD_CONTROL + b"\x00" + bytes(10)


def decode_hsi_response(payload: bytes) -> tuple[float, float, int] | None:
    if len(payload) < 13:
        return None
    return struct.unpack_from("<ffH", payload, 3)


# Models with an RGB/HSI engine (advertised generation codes).
RGB_MODELS: Final[frozenset[str]] = frozenset(
    {"PLX104", "PLX110", "PLX113", "PLX109", "PLM103", "PLM110"}
)


# Colour control is disabled: X60RGB (fw 1.7.0) does not answer 0x100A/0x100B,
# so the real colour commands still have to be captured from ZY Vega.
COLOR_CONTROL_ENABLED: Final = False


def is_rgb_model(model_code: str | None) -> bool:
    return COLOR_CONTROL_ENABLED and model_code in RGB_MODELS


def encode_read(value_len: int) -> bytes:
    """Read request: target + operation 0 + zero-filled value of the command's size."""
    return _SUBCMD_CONTROL + b"\x00" + bytes(value_len)


def encode_query() -> bytes:
    return _SUBCMD_CONTROL + b"\x00\x00"


# --- Frame decoding ----------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Response:
    command: int
    sequence: int
    payload: bytes


def parse_frame(data: bytes) -> Response:
    """Decode an incoming notification frame.

    Raises `ProtocolError` if the frame is malformed or CRC fails.
    """
    if len(data) < _HEADER_LEN + 6 + 2:  # header + (dir+seq+cmd) + crc
        raise ProtocolError(f"frame too short: {len(data)} bytes")
    if data[:2] != _MAGIC_HEADER:
        raise ProtocolError("invalid magic header")

    declared_body_len = int.from_bytes(data[2:4], "little")
    expected_total = _HEADER_LEN + declared_body_len + 2
    if len(data) != expected_total:
        raise ProtocolError(
            f"length mismatch: header says {declared_body_len}, got {len(data) - _FRAME_OVERHEAD}"
        )

    body = data[_HEADER_LEN:-2]
    received_crc = int.from_bytes(data[-2:], "little")
    if received_crc != crc16_xmodem(body):
        raise ProtocolError("CRC mismatch")

    sequence = int.from_bytes(body[2:4], "little")
    command = int.from_bytes(body[4:6], "little")
    payload = body[6:]
    return Response(command=command, sequence=sequence, payload=payload)


def decode_brightness_response(payload: bytes) -> float | None:
    if len(payload) < 7:
        return None
    return struct.unpack("<f", payload[3:7])[0]


def decode_color_temp_response(payload: bytes) -> int | None:
    if len(payload) < 5:
        return None
    return int.from_bytes(payload[3:5], "little")


def decode_power_response(payload: bytes) -> bool | None:
    # Payload: target(2) + operation(1) + value(1). Byte 2 is the operation
    # (1 = set echo), the actual power state is byte 3.
    if len(payload) < 4:
        return None
    return payload[3] == 0x01


def decode_firmware_response(payload: bytes) -> str:
    return payload.decode("utf-8", errors="replace").strip("\x00").strip()
