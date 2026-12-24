"""Exact byte-for-byte scrcpy v5.1 binary wire protocol implementation.

Verified directly against Genymobile/scrcpy tag `v5.1`:
- ControlMessage.java
- ControlMessageReader.java
- DeviceMessageWriter.java
- Binary.java
- Streamer.java
- VideoCodec.java
"""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass
from enum import IntEnum

SCRCPY_SERVER_VERSION = "5.1"

DEVICE_NAME_FIELD_LENGTH = 64
MESSAGE_MAX_SIZE = 1 << 18  # 256 KiB
CLIPBOARD_TEXT_MAX_LENGTH = MESSAGE_MAX_SIZE - 14
INJECT_TEXT_MAX_LENGTH = 300

PACKET_FLAG_SESSION = 1 << 63
PACKET_FLAG_CONFIG = 1 << 62
PACKET_FLAG_KEY_FRAME = 1 << 61
PACKET_PTS_MASK = (1 << 61) - 1

COPY_KEY_NONE = 0
COPY_KEY_COPY = 1
COPY_KEY_CUT = 2

# Android MotionEvent actions
AMOTION_EVENT_ACTION_DOWN = 0
AMOTION_EVENT_ACTION_UP = 1
AMOTION_EVENT_ACTION_MOVE = 2
AMOTION_EVENT_ACTION_CANCEL = 3

# Android KeyEvent actions
AKEY_EVENT_ACTION_DOWN = 0
AKEY_EVENT_ACTION_UP = 1

# Well-known pointer IDs used by scrcpy
POINTER_ID_MOUSE = -1 & 0xFFFFFFFFFFFFFFFF
POINTER_ID_GENERIC_FINGER = -2 & 0xFFFFFFFFFFFFFFFF
POINTER_ID_VIRTUAL_FINGER = -3 & 0xFFFFFFFFFFFFFFFF


class VideoCodecId(IntEnum):
    H264 = 0x68_32_36_34
    H265 = 0x68_32_36_35
    AV1 = 0x00_61_76_31
    VP8 = 0x00_76_70_38
    VP9 = 0x00_76_70_39

    @property
    def ffmpeg_name(self) -> str:
        return {
            VideoCodecId.H264: "h264",
            VideoCodecId.H265: "hevc",
            VideoCodecId.AV1: "av1",
            VideoCodecId.VP8: "vp8",
            VideoCodecId.VP9: "vp9",
        }[self]


class ControlMessageType(IntEnum):
    INJECT_KEYCODE = 0
    INJECT_TEXT = 1
    INJECT_TOUCH_EVENT = 2
    INJECT_SCROLL_EVENT = 3
    BACK_OR_SCREEN_ON = 4
    EXPAND_NOTIFICATION_PANEL = 5
    EXPAND_SETTINGS_PANEL = 6
    COLLAPSE_PANELS = 7
    GET_CLIPBOARD = 8
    SET_CLIPBOARD = 9
    SET_DISPLAY_POWER = 10
    ROTATE_DEVICE = 11
    UHID_CREATE = 12
    UHID_INPUT = 13
    UHID_DESTROY = 14
    OPEN_HARD_KEYBOARD_SETTINGS = 15
    START_APP = 16
    RESET_VIDEO = 17
    CAMERA_SET_TORCH = 18
    CAMERA_ZOOM_IN = 19
    CAMERA_ZOOM_OUT = 20
    RESIZE_DISPLAY = 21
    SCAN_FILE = 22


class DeviceMessageType(IntEnum):
    CLIPBOARD = 0
    ACK_CLIPBOARD = 1
    UHID_OUTPUT = 2


@dataclass(frozen=True, slots=True)
class SessionMeta:
    width: int
    height: int
    is_client_resize: bool


@dataclass(frozen=True, slots=True)
class FrameMeta:
    pts_us: int
    packet_size: int
    is_config: bool
    is_keyframe: bool


@dataclass(frozen=True, slots=True)
class DeviceMessage:
    type: DeviceMessageType
    text: str | None = None
    sequence: int | None = None
    uhid_id: int | None = None
    data: bytes | None = None


def _utf8_truncate(text: str, max_bytes: int) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    # Truncate cleanly on UTF-8 character boundary.
    end = max_bytes
    while end > 0 and (raw[end] & 0xC0) == 0x80:
        end -= 1
    return raw[:end]


def float_to_u16_fixed(value: float) -> int:
    """Match Binary.u16FixedPointToFloat: 0xffff -> 1.0, else u16 / 65536."""
    if value <= 0.0:
        return 0
    if value >= 1.0:
        return 0xFFFF
    return int(value * 65536.0) & 0xFFFF


def u16_fixed_to_float(raw: int) -> float:
    raw &= 0xFFFF
    return 1.0 if raw == 0xFFFF else raw / 65536.0


def float_to_i16_fixed(value: float) -> int:
    """Match Binary.i16FixedPointToFloat: 0x7fff -> 1.0, else i16 / 32768."""
    if value <= -1.0:
        return -0x8000
    if value >= 1.0:
        return 0x7FFF
    return int(value * 32768.0)


def i16_fixed_to_float(raw: int) -> float:
    return 1.0 if raw == 0x7FFF else raw / 32768.0


def _pack_position(x: int, y: int, screen_width: int, screen_height: int) -> bytes:
    if not (0 <= screen_width <= 0xFFFF and 0 <= screen_height <= 0xFFFF):
        raise ValueError(f"screen dimensions out of uint16 range: {screen_width}x{screen_height}")
    return struct.pack(">iiHH", int(x), int(y), int(screen_width), int(screen_height))


def encode_empty(msg_type: ControlMessageType) -> bytes:
    return struct.pack(">B", int(msg_type))


def encode_inject_keycode(action: int, keycode: int, repeat: int = 0, meta_state: int = 0) -> bytes:
    return struct.pack(
        ">BBiii",
        ControlMessageType.INJECT_KEYCODE,
        action & 0xFF,
        keycode,
        repeat,
        meta_state,
    )


def encode_inject_text(text: str) -> bytes:
    raw = _utf8_truncate(text, INJECT_TEXT_MAX_LENGTH)
    return struct.pack(">BI", ControlMessageType.INJECT_TEXT, len(raw)) + raw


def encode_inject_touch_event(
    action: int,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    pointer_id: int = POINTER_ID_GENERIC_FINGER,
    pressure: float = 1.0,
    action_button: int = 0,
    buttons: int = 0,
) -> bytes:
    p_u16 = float_to_u16_fixed(pressure if action != AMOTION_EVENT_ACTION_UP else 0.0)
    return (
        struct.pack(">BBQ", ControlMessageType.INJECT_TOUCH_EVENT, action & 0xFF, pointer_id & 0xFFFFFFFFFFFFFFFF)
        + _pack_position(x, y, screen_width, screen_height)
        + struct.pack(">Hii", p_u16, action_button, buttons)
    )


def encode_inject_scroll_event(
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    h_scroll: float,
    v_scroll: float,
    buttons: int = 0,
) -> bytes:
    """In scrcpy v5.1, scroll range is [-16.0, 16.0] mapped onto i16 fixed-point [-1, 1]."""
    h_norm = max(-1.0, min(1.0, h_scroll / 16.0))
    v_norm = max(-1.0, min(1.0, v_scroll / 16.0))
    return (
        struct.pack(">B", ControlMessageType.INJECT_SCROLL_EVENT)
        + _pack_position(x, y, screen_width, screen_height)
        + struct.pack(">hhi", float_to_i16_fixed(h_norm), float_to_i16_fixed(v_norm), buttons)
    )


def encode_back_or_screen_on(action: int = AKEY_EVENT_ACTION_DOWN) -> bytes:
    return struct.pack(">BB", ControlMessageType.BACK_OR_SCREEN_ON, action & 0xFF)


def encode_get_clipboard(copy_key: int = COPY_KEY_NONE) -> bytes:
    return struct.pack(">BB", ControlMessageType.GET_CLIPBOARD, copy_key & 0xFF)


def encode_set_clipboard(text: str, paste: bool = False, sequence: int = 0) -> bytes:
    raw = _utf8_truncate(text, CLIPBOARD_TEXT_MAX_LENGTH)
    return (
        struct.pack(
            ">BQBI",
            ControlMessageType.SET_CLIPBOARD,
            sequence & 0xFFFFFFFFFFFFFFFF,
            1 if paste else 0,
            len(raw),
        )
        + raw
    )


def encode_set_display_power(on: bool) -> bytes:
    return struct.pack(">BB", ControlMessageType.SET_DISPLAY_POWER, 1 if on else 0)


def encode_expand_notification_panel() -> bytes:
    return encode_empty(ControlMessageType.EXPAND_NOTIFICATION_PANEL)


def encode_expand_settings_panel() -> bytes:
    return encode_empty(ControlMessageType.EXPAND_SETTINGS_PANEL)


def encode_collapse_panels() -> bytes:
    return encode_empty(ControlMessageType.COLLAPSE_PANELS)


def encode_rotate_device() -> bytes:
    return encode_empty(ControlMessageType.ROTATE_DEVICE)


def encode_reset_video() -> bytes:
    return encode_empty(ControlMessageType.RESET_VIDEO)


def encode_start_app(package_or_name: str) -> bytes:
    """In scrcpy v5.1, START_APP uses a 1-byte length prefix (parseString(1))."""
    raw = _utf8_truncate(package_or_name, 255)
    return struct.pack(">BB", ControlMessageType.START_APP, len(raw)) + raw


def encode_resize_display(width: int, height: int) -> bytes:
    if not (0 < width <= 0xFFFF and 0 < height <= 0xFFFF):
        raise ValueError(f"invalid display size: {width}x{height}")
    return struct.pack(">BHH", ControlMessageType.RESIZE_DISPLAY, width, height)


def encode_scan_file(path: str) -> bytes:
    raw = _utf8_truncate(path, MESSAGE_MAX_SIZE - 5)
    return struct.pack(">BI", ControlMessageType.SCAN_FILE, len(raw)) + raw


def encode_text_smart(text: str, sequence: int = 1) -> tuple[str, bytes]:
    """Route ASCII to INJECT_TEXT (fast); Unicode/Vietnamese/emoji to SET_CLIPBOARD(paste=True)."""
    if text.isascii() and len(text) <= INJECT_TEXT_MAX_LENGTH:
        return "inject_text", encode_inject_text(text)
    return "clipboard_paste", encode_set_clipboard(text, paste=True, sequence=sequence)


def parse_video_codec_header(header4: bytes) -> VideoCodecId | None:
    """Parse 4-byte stream header sent by scrcpy v5.1 Streamer.writeVideoHeader().

    Returns None for disabled/error stream markers (0 = disabled, 1 = config error).
    """
    if len(header4) != 4:
        raise ValueError(f"Expected 4-byte video codec header, got {len(header4)}")
    (code,) = struct.unpack(">I", header4)
    if code == 0:
        return None
    if code == 1:
        raise RuntimeError("scrcpy-server reported video configuration error (code=1)")
    return VideoCodecId(code)


def parse_stream_meta_12(meta12: bytes) -> SessionMeta | FrameMeta:
    """Parse 12-byte metadata header from scrcpy v5.1 video socket."""
    if len(meta12) != 12:
        raise ValueError(f"Expected 12-byte stream metadata, got {len(meta12)}")
    first_u64, packet_size = struct.unpack(">QI", meta12)
    if first_u64 & PACKET_FLAG_SESSION:
        flags, width, height = struct.unpack(">III", meta12)
        return SessionMeta(width=width, height=height, is_client_resize=bool(flags & 1))
    is_config = bool(first_u64 & PACKET_FLAG_CONFIG)
    is_keyframe = bool(first_u64 & PACKET_FLAG_KEY_FRAME)
    pts_us = 0 if is_config else (first_u64 & PACKET_PTS_MASK)
    return FrameMeta(
        pts_us=pts_us,
        packet_size=packet_size,
        is_config=is_config,
        is_keyframe=is_keyframe,
    )


async def parse_device_message(reader: asyncio.StreamReader) -> DeviceMessage:
    """Read one DeviceMessage from scrcpy v5.1 control socket."""
    msg_type_raw = await reader.readexactly(1)
    msg_type = DeviceMessageType(msg_type_raw[0])
    if msg_type == DeviceMessageType.CLIPBOARD:
        (length,) = struct.unpack(">I", await reader.readexactly(4))
        payload = await reader.readexactly(length)
        return DeviceMessage(type=msg_type, text=payload.decode("utf-8", errors="replace"))
    if msg_type == DeviceMessageType.ACK_CLIPBOARD:
        (seq,) = struct.unpack(">Q", await reader.readexactly(8))
        return DeviceMessage(type=msg_type, sequence=seq)
    if msg_type == DeviceMessageType.UHID_OUTPUT:
        uhid_id, length = struct.unpack(">HH", await reader.readexactly(4))
        data = await reader.readexactly(length)
        return DeviceMessage(type=msg_type, uhid_id=uhid_id, data=data)
    raise ValueError(f"Unsupported DeviceMessage type: {msg_type}")


def parse_device_name(raw64: bytes) -> str:
    if len(raw64) != DEVICE_NAME_FIELD_LENGTH:
        raise ValueError(f"Expected {DEVICE_NAME_FIELD_LENGTH}-byte device name field, got {len(raw64)}")
    return raw64.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
