"""Tests for upgraded Executor actions, ResourceGovernor, and Streamable HTTP MCP Server."""

from __future__ import annotations

import asyncio
import json
import unittest
import urllib.error
import urllib.request

from nexus_engine.device.governor import ResourceGovernor
from nexus_engine.executor.engine import ContinuousExecutor, TaskStatus
from nexus_engine.mcp.http_server import StreamableHttpMcpServer
from nexus_engine.mcp.server import NexusMcpServer
from nexus_engine.state.vse import UiElement, UiPhase, VisualStateEngine
from nexus_engine.vision.tier0 import Tier0Analyzer


class MockAdapter:
    def __init__(self, vse: VisualStateEngine | None = None, reveal_on_swipe: int = 2) -> None:
        self.events: list[str] = []
        self.swipes = 0
        self.vse = vse
        self.reveal_on_swipe = reveal_on_swipe

    async def tap(self, x: int, y: int) -> None:
        self.events.append(f"tap:{x},{y}")

    async def swipe(self, x0: int, y0: int, x1: int, y1: int, duration_ms: int = 260) -> None:
        self.swipes += 1
        self.events.append(f"swipe:{self.swipes}")
        if self.vse is not None:
            t0 = Tier0Analyzer()
            frame = bytes([(100 + self.swipes * 25) % 255]) * (64 * 64)
            if self.swipes >= self.reveal_on_swipe:
                self.vse.set_elements([UiElement(7, "button", "Mục tiêu", (100, 200, 300, 280), 0.95, "track+ocr")])
            for _ in range(3):
                await self.vse.ingest_tier0_async(t0.analyze(frame, 64, 64))

    async def type_text(self, text: str) -> str:
        self.events.append(f"text:{text}")
        return "inject_text"

    async def press_key(self, keycode: int) -> None:
        self.events.append(f"key:{keycode}")

    async def launch_app(self, package: str) -> None:
        self.events.append(f"launch:{package}")

    async def back(self) -> None:
        self.events.append("back")


class TestExecutorExtensionsAndHttpMcp(unittest.TestCase):
    def test_tap_target_assert_conditional_and_scroll_until(self) -> None:
        async def _run() -> None:
            vse = VisualStateEngine("ext-dev", settle_frames=2)
            t0 = Tier0Analyzer()
            adapter = MockAdapter(vse=vse, reveal_on_swipe=2)
            ex = ContinuousExecutor("ext-dev", vse, adapter)

            # Seed settled frame
            for _ in range(3):
                await vse.ingest_tier0_async(t0.analyze(bytes([180]) * (64 * 64), 64, 64))

            rec = ex.start_task(
                goal="Scroll until target appears, assert, tap by label, branch conditionally",
                steps=[
                    {"action": "scroll_until", "label": "Mục tiêu", "max_swipes": 4},
                    {"action": "assert_state", "label": "Mục tiêu"},
                    {"action": "tap_target", "label": "Mục tiêu"},
                    {
                        "action": "conditional",
                        "if_phase": UiPhase.IDLE_SETTLED.value,
                        "then_steps": [{"action": "extract_state"}],
                        "else_steps": [{"action": "back"}],
                    },
                ],
            )
            done = await ex.wait_done(rec.task_id, timeout=5.0)
            self.assertEqual(done.status, TaskStatus.COMPLETED)
            self.assertEqual(adapter.swipes, 2)
            self.assertIn("tap:200,240", adapter.events)

        asyncio.run(_run())

    def test_resource_governor_recommendations(self) -> None:
        gov = ResourceGovernor()
        idle = gov.recommend(is_active_task=False, managed_device_count=1)
        self.assertLessEqual(idle.max_fps, 10)
        status = gov.status()
        self.assertIn("memory", status)

    def test_streamable_http_mcp_auth_and_host_guard(self) -> None:
        async def _run() -> None:
            mcp = NexusMcpServer()
            http_srv = StreamableHttpMcpServer(mcp, host="127.0.0.1", port=0, auth_token="secret-token")
            port = await http_srv.start()

            def _req(path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers or {})
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            try:
                # Missing auth -> 401
                code, _ = await asyncio.to_thread(_req, "/health")
                self.assertEqual(code, 401)

                # Bad Host header (DNS rebinding guard) -> 403
                code, _ = await asyncio.to_thread(_req, "/health", "GET", None, {"Authorization": "Bearer secret-token", "Host": "evil.example"})
                self.assertEqual(code, 403)

                # Valid health
                hdr = {"Authorization": "Bearer secret-token", "Content-Type": "application/json"}
                code, payload = await asyncio.to_thread(_req, "/health", "GET", None, hdr)
                self.assertEqual(code, 200)
                self.assertTrue(payload["ok"])

                # Valid POST /mcp initialize & device_register
                code, init_resp = await asyncio.to_thread(_req, "/mcp", "POST", {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, hdr)
                self.assertEqual(code, 200)
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "nexus-android-engine")

                code, reg_resp = await asyncio.to_thread(
                    _req,
                    "/mcp",
                    "POST",
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "device_register", "arguments": {"device_id": "http-dev"}}},
                    hdr,
                )
                self.assertEqual(code, 200)
                self.assertFalse(reg_resp["result"]["isError"])
            finally:
                await http_srv.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
