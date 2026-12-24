"""End-to-end subprocess test for the zero-dependency MCP stdio server."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestMcpServerStdio(unittest.TestCase):
    def test_mcp_handshake_tools_and_resources(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nexus_doctor", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "device_register", "arguments": {"device_id": "emu-1"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "observe_state", "arguments": {"device_id": "emu-1"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "nexus://devices/emu-1/state"}},
        ]
        stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "nexus_engine", "serve"],
            cwd=str(ROOT),
            input=stdin_payload,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        # Notification emits no response -> 7 responses expected.
        self.assertEqual(len(lines), 7)
        by_id = {m["id"]: m for m in lines}

        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "nexus-android-engine")
        tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
        self.assertIn("task_run", tool_names)
        self.assertIn("observe_state", tool_names)
        self.assertIn("input_swipe", tool_names)

        doc_payload = json.loads(by_id[3]["result"]["content"][0]["text"])
        self.assertIn("ffmpeg", doc_payload)
        self.assertFalse(by_id[3]["result"]["isError"])

        state_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertEqual(state_payload["device_id"], "emu-1")
        self.assertEqual(state_payload["phase"], "UNKNOWN")

        res_uris = {r["uri"] for r in by_id[6]["result"]["resources"]}
        self.assertIn("nexus://devices/emu-1/state", res_uris)
        read_data = json.loads(by_id[7]["result"]["contents"][0]["text"])
        self.assertEqual(read_data["device_id"], "emu-1")


if __name__ == "__main__":
    unittest.main()
