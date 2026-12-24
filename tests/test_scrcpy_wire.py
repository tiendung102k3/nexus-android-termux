"""Byte-for-byte wire protocol tests verified against Genymobile/scrcpy tag v5.1."""

from __future__ import annotations

import asyncio
import struct
import unittest

from nexus_engine.protocol.scrcpy_wire import (
    AMOTION_EVENT_ACTION_DOWN,
    AMOTION_EVENT_ACTION_UP,
    PACKET_FLAG_CONFIG,
    PACKET_FLAG_KEY_FRAME,
    PACKET_FLAG_SESSION,
    POINTER_ID_GENERIC_FINGER,
    ControlMessageType,
    DeviceMessageType,
    FrameMeta,
    SessionMeta,
    VideoCodecId,
    encode_inject_keycode,
    encode_inject_scroll_event,
    encode_inject_text,
    encode_inject_touch_event,
    encode_resize_display,
    encode_scan_file,
    encode_set_clipboard,
    encode_start_app,
    encode_text_smart,
    float_to_u16_fixed,
    i16_fixed_to_float,
    parse_device_message,
    parse_device_name,
    parse_stream_meta_12,
    parse_video_codec_header,
    u16_fixed_to_float,
)


class TestScrcpyV51Wire(unittest.TestCase):
    def test_video_codec_header(self) -> None:
        self.assertEqual(parse_video_codec_header(b"h264"), VideoCodecId.H264)
        self.assertEqual(parse_video_codec_header(b"h265"), VideoCodecId.H265)
        self.assertEqual(parse_video_codec_header(b"\x00av1"), VideoCodecId.AV1)
        self.assertIsNone(parse_video_codec_header(b"\x00\x00\x00\x00"))
        with self.assertRaises(RuntimeError):
            parse_video_codec_header(b"\x00\x00\x00\x01")

    def test_session_and_frame_meta_12(self) -> None:
        sess = struct.pack(">III", (PACKET_FLAG_SESSION >> 32) | 1, 1080, 2400)
        parsed = parse_stream_meta_12(sess)
        self.assertIsInstance(parsed, SessionMeta)
        self.assertEqual((parsed.width, parsed.height, parsed.is_client_resize), (1080, 2400, True))

        cfg = struct.pack(">QI", PACKET_FLAG_CONFIG, 42)
        parsed_cfg = parse_stream_meta_12(cfg)
        self.assertIsInstance(parsed_cfg, FrameMeta)
        self.assertTrue(parsed_cfg.is_config)
        self.assertFalse(parsed_cfg.is_keyframe)
        self.assertEqual(parsed_cfg.packet_size, 42)

        kf = struct.pack(">QI", PACKET_FLAG_KEY_FRAME | 123456, 8192)
        parsed_kf = parse_stream_meta_12(kf)
        self.assertIsInstance(parsed_kf, FrameMeta)
        self.assertFalse(parsed_kf.is_config)
        self.assertTrue(parsed_kf.is_keyframe)
        self.assertEqual((parsed_kf.pts_us, parsed_kf.packet_size), (123456, 8192))

    def test_fixed_point_helpers(self) -> None:
        self.assertEqual(float_to_u16_fixed(0.0), 0)
        self.assertEqual(float_to_u16_fixed(1.0), 0xFFFF)
        self.assertAlmostEqual(u16_fixed_to_float(0xFFFF), 1.0)
        self.assertAlmostEqual(u16_fixed_to_float(0x8000), 0.5)
        self.assertAlmostEqual(i16_fixed_to_float(0x7FFF), 1.0)
        self.assertAlmostEqual(i16_fixed_to_float(-0x8000), -1.0)

    def test_inject_touch_event_layout(self) -> None:
        pkt = encode_inject_touch_event(AMOTION_EVENT_ACTION_DOWN, 540, 1200, 1080, 2400, pressure=1.0)
        # 1 type + 1 action + 8 pointer + 4 x + 4 y + 2 w + 2 h + 2 pressure + 4 actionBtn + 4 buttons = 32 bytes
        self.assertEqual(len(pkt), 32)
        mtype, action, ptr, x, y, w, h, p, ab, btns = struct.unpack(">BBQiiHHHii", pkt)
        self.assertEqual(mtype, ControlMessageType.INJECT_TOUCH_EVENT)
        self.assertEqual(action, AMOTION_EVENT_ACTION_DOWN)
        self.assertEqual(ptr, POINTER_ID_GENERIC_FINGER)
        self.assertEqual((x, y, w, h, p, ab, btns), (540, 1200, 1080, 2400, 0xFFFF, 0, 0))

        pkt_up = encode_inject_touch_event(AMOTION_EVENT_ACTION_UP, 540, 1200, 1080, 2400, pressure=1.0)
        _, _, _, _, _, _, _, p_up, _, _ = struct.unpack(">BBQiiHHHii", pkt_up)
        self.assertEqual(p_up, 0)

    def test_inject_keycode_layout(self) -> None:
        pkt = encode_inject_keycode(0, 66, 0, 0)  # ENTER
        self.assertEqual(len(pkt), 14)
        self.assertEqual(struct.unpack(">BBiii", pkt), (ControlMessageType.INJECT_KEYCODE, 0, 66, 0, 0))

    def test_inject_scroll_layout(self) -> None:
        pkt = encode_inject_scroll_event(500, 800, 1080, 2400, 0.0, -8.0)
        self.assertEqual(len(pkt), 21)
        mtype, x, y, w, h, hs, vs, btns = struct.unpack(">BiiHHhhi", pkt)
        self.assertEqual((mtype, x, y, w, h, btns), (ControlMessageType.INJECT_SCROLL_EVENT, 500, 800, 1080, 2400, 0))
        self.assertEqual(hs, 0)
        self.assertAlmostEqual(i16_fixed_to_float(vs) * 16.0, -8.0, places=2)

    def test_start_app_uses_1byte_length_and_scan_file_uses_4byte(self) -> None:
        pkg = "com.android.settings"
        pkt = encode_start_app(pkg)
        self.assertEqual(pkt[0], ControlMessageType.START_APP)
        self.assertEqual(pkt[1], len(pkg))
        self.assertEqual(pkt[2:].decode("utf-8"), pkg)

        path = "/sdcard/test.png"
        spkt = encode_scan_file(path)
        self.assertEqual(spkt[0], ControlMessageType.SCAN_FILE)
        self.assertEqual(struct.unpack(">I", spkt[1:5])[0], len(path))
        self.assertEqual(spkt[5:].decode("utf-8"), path)

    def test_unicode_text_smart_routing(self) -> None:
        route_ascii, pkt_ascii = encode_text_smart("hello nexus")
        self.assertEqual(route_ascii, "inject_text")
        self.assertEqual(pkt_ascii[0], ControlMessageType.INJECT_TEXT)
        self.assertEqual(pkt_ascii, encode_inject_text("hello nexus"))

        vi_text = "Xin chào Việt Nam 🚀"
        route_vi, pkt_vi = encode_text_smart(vi_text, sequence=7)
        self.assertEqual(route_vi, "clipboard_paste")
        self.assertEqual(pkt_vi[0], ControlMessageType.SET_CLIPBOARD)
        self.assertEqual(pkt_vi, encode_set_clipboard(vi_text, paste=True, sequence=7))
        seq, paste, length = struct.unpack(">QBI", pkt_vi[1:14])
        self.assertEqual((seq, paste), (7, 1))
        self.assertEqual(pkt_vi[14 : 14 + length].decode("utf-8"), vi_text)

    def test_resize_display_and_device_name(self) -> None:
        pkt = encode_resize_display(1280, 720)
        self.assertEqual(struct.unpack(">BHH", pkt), (ControlMessageType.RESIZE_DISPLAY, 1280, 720))
        raw_name = b"Pixel_9_Pro" + b"\x00" * (64 - len("Pixel_9_Pro"))
        self.assertEqual(parse_device_name(raw_name), "Pixel_9_Pro")

    def test_parse_device_message(self) -> None:
        async def _run() -> None:
            reader = asyncio.StreamReader()
            text = "Chào bạn".encode("utf-8")
            reader.feed_data(struct.pack(">BI", DeviceMessageType.CLIPBOARD, len(text)) + text)
            reader.feed_data(struct.pack(">BQ", DeviceMessageType.ACK_CLIPBOARD, 99))
            reader.feed_eof()
            m1 = await parse_device_message(reader)
            m2 = await parse_device_message(reader)
            self.assertEqual(m1.type, DeviceMessageType.CLIPBOARD)
            self.assertEqual(m1.text, "Chào bạn")
            self.assertEqual(m2.type, DeviceMessageType.ACK_CLIPBOARD)
            self.assertEqual(m2.sequence, 99)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
