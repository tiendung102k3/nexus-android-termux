"""Command-line entry point for Nexus Android Termux (Python + Node.js)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys

from nexus_engine.device.manager import DeviceManager
from nexus_engine.doctor import run_doctor
from nexus_engine.mcp.http_server import StreamableHttpMcpServer
from nexus_engine.mcp.server import NexusMcpServer

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nexus", description="Nexus Android Termux Automation Engine CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Run Termux ARM64 environment & capability probe")
    sub.add_parser("devices", help="List USB/Wireless ADB targets and managed sessions")
    sub.add_parser("serve", help="Run MCP server over stdio (JSON-RPC 2.0)")

    p_http = sub.add_parser("serve-http", help="Run Streamable HTTP MCP server (`POST /mcp`)")
    p_http.add_argument("--host", default="127.0.0.1")
    p_http.add_argument("--port", type=int, default=8765)
    p_http.add_argument("--auth-token", default=os.environ.get("NEXUS_AUTH_TOKEN"))

    p_dash = sub.add_parser("dashboard", help="Launch optional Node.js Web Dashboard (decoupled from MCP)")
    p_dash.add_argument("--host", default="127.0.0.1")
    p_dash.add_argument("--port", type=int, default=8780)
    p_dash.add_argument("--mcp-url", default="http://127.0.0.1:8765/mcp")

    p_up = sub.add_parser("up", help="Start HTTP MCP + optional Node.js Dashboard via Node.js supervisor")
    p_up.add_argument("--host", default="127.0.0.1")
    p_up.add_argument("--mcp-port", type=int, default=8765)
    p_up.add_argument("--dash-port", type=int, default=8780)

    args = parser.parse_args(argv)
    if args.command == "doctor":
        print(json.dumps(run_doctor(), indent=2, ensure_ascii=False))
        return 0
    if args.command == "devices":
        mgr = DeviceManager()
        print(json.dumps(asyncio.run(mgr.discover_adb()), indent=2, ensure_ascii=False))
        return 0
    if args.command == "serve":
        server = NexusMcpServer()
        asyncio.run(server.serve_stdio())
        return 0
    if args.command == "serve-http":
        mcp = NexusMcpServer()
        http_srv = StreamableHttpMcpServer(mcp, host=args.host, port=args.port, auth_token=args.auth_token)

        async def _run_http() -> None:
            port = await http_srv.start()
            print(f"Nexus Streamable HTTP MCP listening on http://{args.host}:{port}/mcp", flush=True)
            try:
                await http_srv.serve_forever()
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
            finally:
                await http_srv.close()

        asyncio.run(_run_http())
        return 0
    if args.command in ("dashboard", "up"):
        node_bin = shutil.which("node")
        if not node_bin:
            print("ERROR: `node` not found (run `pkg install nodejs`).", file=sys.stderr)
            return 1
        env = dict(os.environ)
        env["NEXUS_DASH_HOST"] = args.host
        if args.command == "dashboard":
            entry = PROJECT_ROOT / "dashboard" / "server.mjs"
            env["NEXUS_DASH_PORT"] = str(args.port)
            env["NEXUS_MCP_URL"] = args.mcp_url
        else:
            entry = PROJECT_ROOT / "scripts" / "nexus-up.mjs"
            env["NEXUS_MCP_HOST"] = args.host
            env["NEXUS_MCP_PORT"] = str(args.mcp_port)
            env["NEXUS_DASH_PORT"] = str(args.dash_port)
        return subprocess.call([node_bin, str(entry)], env=env)

    print(f"Unknown command: {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
