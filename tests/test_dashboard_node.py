"""End-to-end test for optional zero-dep Node.js Web Dashboard connected to StreamableHttpMcpServer."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import socket
import subprocess
import time
import unittest
import urllib.error
import urllib.request

from nexus_engine.mcp.http_server import StreamableHttpMcpServer
from nexus_engine.mcp.server import NexusMcpServer

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestNodeDashboard(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_dashboard_connects_to_mcp_http_and_enforces_allowlist(self) -> None:
        async def _run() -> None:
            mcp = NexusMcpServer()
            http_srv = StreamableHttpMcpServer(mcp, host="127.0.0.1", port=0)
            mcp_port = await http_srv.start()
            dash_port = _free_port()
            env = dict(os.environ)
            env["NEXUS_DASH_HOST"] = "127.0.0.1"
            env["NEXUS_DASH_PORT"] = str(dash_port)
            env["NEXUS_MCP_URL"] = f"http://127.0.0.1:{mcp_port}/mcp"

            proc = subprocess.Popen(
                [shutil.which("node") or "node", str(ROOT / "dashboard" / "server.mjs")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                # Wait until dashboard HTTP port is ready
                ready = False
                for _ in range(30):
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{dash_port}/api/health", timeout=2) as r:
                            if r.status == 200:
                                ready = True
                                break
                    except OSError:
                        await asyncio.sleep(0.1)
                self.assertTrue(ready, "Node dashboard failed to start")

                def _get(path: str) -> tuple[int, str]:
                    with urllib.request.urlopen(f"http://127.0.0.1:{dash_port}{path}", timeout=5) as r:
                        return r.status, r.read().decode("utf-8")

                def _post(path: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{dash_port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                code, html = await asyncio.to_thread(_get, "/")
                self.assertEqual(code, 200)
                self.assertIn("Nexus Android Termux", html)

                code, ov_raw = await asyncio.to_thread(_get, "/api/overview")
                ov = json.loads(ov_raw)
                self.assertEqual(code, 200)
                self.assertTrue(ov["mcp_online"])

                # Allowed proxy tool call
                code, res = await asyncio.to_thread(_post, "/api/tool", {"name": "device_register", "arguments": {"device_id": "dash-dev"}})
                self.assertEqual(code, 200)
                self.assertTrue(res["ok"])

                # Disallowed arbitrary tool call blocked
                code, bad = await asyncio.to_thread(_post, "/api/tool", {"name": "policy_set", "arguments": {}})
                self.assertEqual(code, 400)
                self.assertFalse(bad["ok"])
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                await http_srv.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
