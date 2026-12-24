"""Tests for ContinuousExecutor, SafetyPolicy, trajectories, pause/resume/cancel & escalation."""

from __future__ import annotations

import asyncio
import unittest

from nexus_engine.executor.engine import ContinuousExecutor, TaskStatus
from nexus_engine.executor.policy import SafetyPolicy
from nexus_engine.executor.trajectories import build_swipe_trajectory
from nexus_engine.state.vse import VisualStateEngine
from nexus_engine.vision.tier0 import Tier0Analyzer


class RecordingAdapter:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def tap(self, x: int, y: int) -> None:
        self.events.append(f"tap:{x},{y}")

    async def swipe(self, x0: int, y0: int, x1: int, y1: int, duration_ms: int = 260) -> None:
        self.events.append(f"swipe:{x0},{y0}->{x1},{y1}:{duration_ms}")

    async def type_text(self, text: str) -> str:
        self.events.append(f"text:{text}")
        return "inject_text" if text.isascii() else "clipboard_paste"

    async def press_key(self, keycode: int) -> None:
        self.events.append(f"key:{keycode}")

    async def launch_app(self, package: str) -> None:
        self.events.append(f"launch:{package}")

    async def back(self) -> None:
        self.events.append("back")


class TestContinuousExecutor(unittest.TestCase):
    def test_bezier_swipe_trajectory(self) -> None:
        pts = build_swipe_trajectory(100, 1500, 100, 400, duration_ms=240, steps=12, curve_offset_px=25.0)
        self.assertEqual(len(pts), 13)
        self.assertEqual((pts[0].x, pts[0].y), (100, 1500))
        self.assertEqual((pts[-1].x, pts[-1].y), (100, 400))
        # Midpoint should be curved laterally away from x=100
        self.assertNotEqual(pts[6].x, 100)

    def test_autonomous_multistep_and_adaptive_wait(self) -> None:
        async def _run() -> None:
            vse = VisualStateEngine("exec-dev", settle_frames=2)
            t0 = Tier0Analyzer()
            adapter = RecordingAdapter()
            ex = ContinuousExecutor("exec-dev", vse, adapter)

            async def _feed_settled_soon() -> None:
                await asyncio.sleep(0.05)
                frame = bytes([180]) * (64 * 64)
                for _ in range(3):
                    await vse.ingest_tier0_async(t0.analyze(frame, 64, 64))

            feeder = asyncio.create_task(_feed_settled_soon())
            rec = ex.start_task(
                goal="Open search and type Vietnamese",
                steps=[
                    {"action": "launch_app", "package": "com.example.app"},
                    {"action": "wait_state", "timeout_s": 2.0},
                    {"action": "tap", "x": 400, "y": 200},
                    {"action": "type_text", "text": "Tìm kiếm"},
                    {"action": "press_key", "keycode": 66},
                ],
            )
            done = await ex.wait_done(rec.task_id, timeout=5.0)
            await feeder
            self.assertEqual(done.status, TaskStatus.COMPLETED)
            self.assertEqual(done.current_step, 5)
            self.assertEqual(
                adapter.events,
                ["launch:com.example.app", "tap:400,200", "text:Tìm kiếm", "key:66"],
            )

        asyncio.run(_run())

    def test_policy_blocks_and_escalates_to_ai(self) -> None:
        async def _run() -> None:
            vse = VisualStateEngine("pol-dev")
            adapter = RecordingAdapter()
            policy = SafetyPolicy(allow_payment_keywords=False)
            ex = ContinuousExecutor("pol-dev", vse, adapter, policy=policy)
            rec = ex.start_task(
                goal="Sensitive keyword check",
                steps=[
                    {"action": "type_text", "text": "nhập mã OTP 123456"},
                    {"action": "back"},
                ],
            )
            await asyncio.sleep(0.05)
            self.assertEqual(rec.status, TaskStatus.WAITING_AI)
            self.assertIsNotNone(rec.escalation)
            # AI decides to skip the blocked step and continue.
            self.assertTrue(ex.respond_escalation("skip"))
            done = await ex.wait_done(rec.task_id, timeout=3.0)
            self.assertEqual(done.status, TaskStatus.COMPLETED)
            self.assertEqual(adapter.events, ["back"])

        asyncio.run(_run())

    def test_pause_resume_and_cancel(self) -> None:
        async def _run() -> None:
            vse = VisualStateEngine("ctrl-dev")
            adapter = RecordingAdapter()
            ex = ContinuousExecutor("ctrl-dev", vse, adapter)
            rec = ex.start_task(
                goal="Wait forever then cancel immediately",
                steps=[{"action": "wait_state", "timeout_s": 10.0}],
            )
            await asyncio.sleep(0.03)
            self.assertTrue(ex.pause())
            self.assertEqual(rec.status, TaskStatus.PAUSED)
            self.assertTrue(ex.resume())
            self.assertEqual(rec.status, TaskStatus.RUNNING)
            self.assertTrue(ex.cancel())
            done = await ex.wait_done(rec.task_id, timeout=1.0)
            self.assertEqual(done.status, TaskStatus.CANCELLED)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
