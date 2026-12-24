"""Integration test for ScrcpyStreamSession against a real scrcpy v5.1 loopback mock server."""

from __future__ import annotations

import asyncio
import shutil
import struct
import subprocess
import unittest

from nexus_engine.protocol.scrcpy_wire import (
    PACKET_FLAG_KEY_FRAME,
    PACKET_FLAG_SESSION,
    DeviceMessageType,
    SessionMeta,
    VideoCodecId,
)
from nexus_engine.transport.scrcpy_session import ScrcpyOptions, ScrcpyStreamSession


class TestScrcpyStreamSession(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_full_v51_handshake_video_decode_and_control_channel(self) -> None:
        # Produce a real tiny H.264 stream once
        gen = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=0x80a0c0:s=320x568:r=30:d=0.4",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-f", "h264", "pipe:1",
            ],
            capture_output=True,
            check=False,
        )
        if gen.returncode != 0 or not gen.stdout:
            self.skipTest("libx264 unavailable")
        h264_bytes = gen.stdout

        async def _run() -> None:
            conn_count = 0
            video_done = asyncio.Event()

            async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                nonlocal conn_count
                conn_count += 1
                if conn_count == 1:
                    # Video socket: dummy byte + 64-byte name + 4-byte codec + 12-byte SessionMeta + FrameMeta + payload
                    writer.write(b"\x00")
                    name = b"NexusMock_Pixel" + b"\x00" * (64 - len("NexusMock_Pixel"))
                    writer.write(name)
                    writer.write(b"h264")
                    sess = struct.pack(">III", (PACKET_FLAG_SESSION >> 32), 320, 568)
                    writer.write(sess)
                    frame_meta = struct.pack(">QI", PACKET_FLAG_KEY_FRAME | 1000, len(h264_bytes))
                    writer.write(frame_meta + h264_bytes)
                    await writer.drain()
                    writer.close()
                    await writer.wait_closed()
                    video_done.set()
                else:
                    # Control socket: send clipboard text + ACK_CLIPBOARD
                    clip = "Chào Nexus!".encode("utf-8")
                    writer.write(struct.pack(">BI", DeviceMessageType.CLIPBOARD, len(clip)) + clip)
                    writer.write(struct.pack(">BQ", DeviceMessageType.ACK_CLIPBOARD, 42))
                    await writer.drain()
                    await video_done.wait()
                    await asyncio.sleep(0.05)
                    writer.close()
                    await writer.wait_closed()

            server = await asyncio.start_server(_handler, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            seen_meta: list[SessionMeta] = []
            seen_clip: list[str] = []
            opts = ScrcpyOptions(decoder_out_width=96, decoder_out_height=170, decoder_pix_fmt="gray")
            sess = ScrcpyStreamSession(
                serial="mock-1",
                options=opts,
                on_clipboard=seen_clip.append,
                on_session_meta=seen_meta.append,
            )
            try:
                await sess.connect_tcp("127.0.0.1", port, start_decoder=True)
                await sess.wait_video_done(timeout=8.0)
                await asyncio.sleep(0.08)

                self.assertEqual(sess.device_name, "NexusMock_Pixel")
                self.assertEqual(sess.codec_id, VideoCodecId.H264)
                self.assertEqual((sess.current_width, sess.current_height), (320, 568))
                self.assertEqual(len(seen_meta), 1)
                self.assertEqual(sess.keyframes_received, 1)
                self.assertEqual(seen_clip, ["Chào Nexus!"])
                self.assertEqual(sess.last_ack_sequence, 42)
                assert sess.decoder is not None
                self.assertGreaterEqual(sess.decoder.decoded_frames, 8)
            finally:
                await sess.close()
                server.close()
                await server.wait_closed()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
