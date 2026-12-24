"""Tests for Tier-1 CV, JPEG snapshots, ByteTracker, InferenceScheduler, Fusion, and XML U2 parser."""

from __future__ import annotations

import asyncio
import shutil
import unittest

from nexus_engine.u2_bridge.client import parse_ui_hierarchy_xml
from nexus_engine.vision.detector import PluggableUiDetector
from nexus_engine.vision.fusion import SemanticNode, fuse_elements
from nexus_engine.vision.ocr import RoiOcrEngine
from nexus_engine.vision.scheduler import InferenceScheduler
from nexus_engine.vision.tier0 import DirtyRoi
from nexus_engine.vision.tier1 import (
    CyclicMotionDetector,
    encode_jpeg_snapshot,
    match_template,
    propose_ui_regions,
)
from nexus_engine.vision.tracker import ByteTracker, Detection


class TestVisionPipeline(unittest.TestCase):
    def test_template_matching_finds_inserted_icon(self) -> None:
        w, h = 64, 64
        bg = bytearray([220]) * (w * h)
        tw, th = 12, 12
        tpl = bytearray([40]) * (tw * th)
        for y in range(th):
            for x in range(tw):
                if 3 <= x < 9 and 3 <= y < 9:
                    tpl[y * tw + x] = 240
        # Paste template at (20, 30)
        for y in range(th):
            for x in range(tw):
                bg[(30 + y) * w + (20 + x)] = tpl[y * tw + x]

        m = match_template(bytes(bg), w, h, bytes(tpl), tw, th, stride=2, min_score=0.9)
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual((m.x, m.y), (20, 30))
        self.assertGreaterEqual(m.score, 0.98)

    def test_cyclic_motion_detector(self) -> None:
        cmd = CyclicMotionDetector(window=6, min_hits=4)
        roi = (DirtyRoi(x=20, y=40, w=12, h=12, mad=20.0),)
        triggered = False
        for _ in range(5):
            triggered, loc = cmd.update(roi, changed_ratio=0.04)
        self.assertTrue(triggered)
        self.assertEqual(loc, (20, 40))

    def test_bytetracker_high_low_confidence_recovery(self) -> None:
        tr = ByteTracker(high_thresh=0.5, low_thresh=0.15, match_iou_high=0.3, match_iou_low=0.2, max_lost=3)
        # Frame 1: high-conf detection -> track_id=1
        t1 = tr.update([Detection(10, 10, 50, 50, conf=0.9, kind="button", label="OK")])
        self.assertEqual(len(t1), 1)
        tid = t1[0].track_id
        # Frame 2: confidence dips to 0.25 (low tier) -> MUST keep same track_id=1!
        t2 = tr.update([Detection(12, 12, 52, 52, conf=0.25, kind="button")])
        self.assertEqual(len(t2), 1)
        self.assertEqual(t2[0].track_id, tid)
        self.assertEqual(t2[0].label, "OK")
        # Frame 3: recovers high confidence -> still same track_id
        t3 = tr.update([Detection(14, 14, 54, 54, conf=0.88, kind="button")])
        self.assertEqual(t3[0].track_id, tid)

    def test_element_fusion_and_xml_parser(self) -> None:
        xml = """
        <hierarchy rotation="0">
          <node text="" resource-id="" class="android.widget.FrameLayout" clickable="false" bounds="[0,0][1080,2400]">
            <node text="Đăng nhập" resource-id="com.app:id/btn_login" class="android.widget.Button" clickable="true" bounds="[100,1000][500,1160]"/>
            <node text="" content-desc="Tìm kiếm" resource-id="com.app:id/search" class="android.widget.ImageButton" clickable="true" bounds="[800,100][920,220]"/>
            <node text="" resource-id="com.app:id/bg" class="android.view.View" clickable="false" bounds="[0,0][100,100]"/>
          </node>
        </hierarchy>
        """
        nodes = parse_ui_hierarchy_xml(xml)
        self.assertEqual(len(nodes), 2)
        filtered = parse_ui_hierarchy_xml(xml, text_filter="đăng nhập")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].resource_id, "com.app:id/btn_login")

        tr = ByteTracker()
        tracks = tr.update([Detection(10, 100, 50, 116, conf=0.9, kind="ui_region")])
        # Scale 10x -> matches [100, 1000, 500, 1160]
        fused = fuse_elements(tracks, semantic_nodes=filtered, scale_x=10.0, scale_y=10.0)
        self.assertEqual(len(fused), 1)
        self.assertEqual(fused[0].label, "Đăng nhập")
        self.assertEqual(fused[0].kind, "button")
        self.assertIn("u2", fused[0].src)

        # Unmatched semantic node gets negative ID
        fused2 = fuse_elements([], semantic_nodes=[SemanticNode("Hủy", "", "", "", (1, 1, 20, 20), True)])
        self.assertEqual(fused2[0].tid, -1)

    def test_detector_and_ocr_graceful_fallback(self) -> None:
        w, h = 96, 160
        frame = bytearray([220]) * (w * h)
        # Checkerboard button area for edge variance
        for y in range(60, 100):
            for x in range(12, 84):
                frame[y * w + x] = 30 if (x // 4) % 2 == 0 else 230
        props = propose_ui_regions(bytes(frame), w, h)
        self.assertGreater(len(props), 0)

        det = PluggableUiDetector(backend="auto")
        res = det.detect(bytes(frame), w, h)
        self.assertGreater(len(res.detections), 0)
        self.assertTrue(det.info()["agpl_free"])

        ocr = RoiOcrEngine(backend="unavailable")
        o_res = ocr.read_region(bytes(frame), w, h, roi=(0, 0, 32, 32))
        self.assertFalse(o_res.available)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_encode_jpeg_snapshot_with_crop(self) -> None:
        frame = bytes([160]) * (96 * 160)
        jpg = encode_jpeg_snapshot(frame, 96, 160, pix_fmt="gray", crop=(10, 10, 48, 48), quality=5)
        self.assertGreater(len(jpg), 100)
        # JPEG magic bytes: FF D8 FF
        self.assertEqual(jpg[:3], b"\xff\xd8\xff")

    def test_inference_scheduler_priority(self) -> None:
        async def _run() -> None:
            sched = InferenceScheduler(max_concurrency=1)
            await sched.start()
            try:
                gate = asyncio.Event()
                order: list[str] = []

                async def _blocker() -> str:
                    await gate.wait()
                    order.append("blocker")
                    return "b"

                async def _make(tag: str):
                    order.append(tag)
                    return tag

                t_block = asyncio.create_task(sched.submit("d1", "tier2", _blocker, priority=1))
                await asyncio.sleep(0.01)
                t_bg = asyncio.create_task(sched.submit("d2", "tier3", lambda: _make("bg"), priority=2))
                t_hi = asyncio.create_task(sched.submit("d3", "tier2", lambda: _make("hi"), priority=0))
                await asyncio.sleep(0.01)
                gate.set()
                await asyncio.gather(t_block, t_bg, t_hi)
                self.assertEqual(order, ["blocker", "hi", "bg"])
                stats = sched.stats()
                self.assertEqual(stats["completed_jobs"], 3)
            finally:
                await sched.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
