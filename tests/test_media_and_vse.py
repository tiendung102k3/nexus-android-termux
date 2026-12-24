"""End-to-end tests: real FFmpeg H.264 encode/decode -> RingBuffer -> Tier 0 -> Visual State Engine."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import unittest

from nexus_engine.media.decoder import DecoderConfig, FFmpegStreamDecoder
from nexus_engine.media.ring_buffer import LatestFrameBuffer
from nexus_engine.state.vse import UiPhase, VisualStateEngine
from nexus_engine.vision.tier0 import Tier0Analyzer


def _make_rect_frame(w: int, h: int, bg: int, box: tuple[int, int, int, int, int] | None = None) -> bytes:
    buf = bytearray([bg]) * (w * h)
    if box is not None:
        x0, y0, x1, y1, val = box
        for y in range(max(0, y0), min(h, y1)):
            off = y * w
            for x in range(max(0, x0), min(w, x1)):
                buf[off + x] = val
    return bytes(buf)


class TestMediaAndVse(unittest.TestCase):
    def test_ring_buffer_drop_oldest(self) -> None:
        rb = LatestFrameBuffer(capacity=2)
        rb.push(4, 4, "gray", b"\x00" * 16)
        rb.push(4, 4, "gray", b"\x01" * 16)
        rb.push(4, 4, "gray", b"\x02" * 16)
        stats = rb.stats()
        self.assertEqual(stats["pushed_total"], 3)
        self.assertEqual(stats["dropped_total"], 1)
        self.assertEqual(rb.latest().data[0], 2)  # type: ignore[union-attr]
        popped = rb.pop_latest()
        self.assertEqual(popped.data[0], 2)  # type: ignore[union-attr]
        self.assertIsNone(rb.latest())

    def test_vse_phases_settled_dialog_secure_blank_and_scroll_end(self) -> None:
        w, h = 96, 160
        t0 = Tier0Analyzer()
        vse = VisualStateEngine("test-dev", settle_frames=3, blank_streak_threshold=2)

        # Feed 4 identical static frames -> IDLE_SETTLED
        static_frame = _make_rect_frame(w, h, 200, (10, 20, 86, 60, 80))
        snap = None
        for _ in range(4):
            snap = vse.ingest_tier0(t0.analyze(static_frame, w, h))
        assert snap is not None
        self.assertEqual(snap.phase, UiPhase.IDLE_SETTLED)
        self.assertTrue(snap.settled)

        # Feed dimmed outer border + bright textured center -> DIALOG_OVERLAY
        dialog_buf = bytearray(_make_rect_frame(w, h, 40, (18, 42, 78, 118, 240)))
        # Add inner buttons for contrast/std inside center dialog
        for y in range(95, 108):
            for x in range(25, 45):
                dialog_buf[y * w + x] = 70
            for x in range(51, 71):
                dialog_buf[y * w + x] = 110
        dialog_frame = bytes(dialog_buf)
        for _ in range(4):
            snap = vse.ingest_tier0(t0.analyze(dialog_frame, w, h))
        assert snap is not None
        self.assertEqual(snap.phase, UiPhase.DIALOG_OVERLAY)

        # Feed 3 pure black frames -> SECURE_BLANK anomaly
        black = b"\x00" * (w * h)
        for _ in range(3):
            snap = vse.ingest_tier0(t0.analyze(black, w, h))
        assert snap is not None
        self.assertEqual(snap.phase, UiPhase.SECURE_BLANK)
        self.assertEqual(snap.active_anomaly, "blank_or_flag_secure_frame")

        # Scroll-end detection on consecutive unchanged hashes
        self.assertFalse(vse.register_scroll_attempt("abcd", "abcd"))
        self.assertTrue(vse.register_scroll_attempt("abcd", "abcd"))
        self.assertFalse(vse.register_scroll_attempt("abcd", "ef01"))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_real_ffmpeg_h264_stream_decode_to_vse(self) -> None:
        async def _run() -> None:
            # Generate a real H.264 Annex-B elementary stream via FFmpeg testsrc.
            gen = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0xcccccc:s=320x568:r=30:d=0.5",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-g",
                    "15",
                    "-f",
                    "h264",
                    "pipe:1",
                ],
                capture_output=True,
                check=False,
            )
            if gen.returncode != 0 or not gen.stdout:
                # Fallback if libx264 is unavailable in a minimal FFmpeg build
                self.skipTest(f"libx264 unavailable: {gen.stderr.decode('utf-8', errors='replace')[:120]}")

            cfg = DecoderConfig(codec="h264", out_width=96, out_height=170, pix_fmt="gray", prefer_hw=False, threads=2)
            dec = FFmpegStreamDecoder(cfg)
            await dec.start()
            await dec.feed(gen.stdout)
            await dec.finish_input()

            self.assertGreaterEqual(dec.decoded_frames, 10)
            frame = dec.latest_frame()
            self.assertIsNotNone(frame)
            assert frame is not None
            t0 = Tier0Analyzer()
            vse = VisualStateEngine("ffmpeg-test", settle_frames=2)
            snap = None
            for _ in range(3):
                snap = await vse.ingest_tier0_async(t0.analyze(frame.data, frame.width, frame.height, frame.pix_fmt))
            assert snap is not None
            self.assertEqual(snap.phase, UiPhase.IDLE_SETTLED)
            self.assertTrue(snap.settled)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
