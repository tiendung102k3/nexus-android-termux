"""Zero-dependency Streamable HTTP MCP transport (`POST /mcp` + optional auth & Host guard)."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from nexus_engine.mcp.server import NexusMcpServer

_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _http_response(status: int, reason: str, body: bytes, content_type: str = "application/json", extra_headers: dict[str, str] | None = None) -> bytes:
    headers = [
        f"HTTP/1.1 {status} {reason}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            headers.append(f"{k}: {v}")
    return ("\r\n".join(headers) + "\r\n\r\n").encode("latin-1") + body


class StreamableHttpMcpServer:
    """Lightweight async HTTP/1.1 MCP endpoint supporting loopback Host guard & Bearer auth."""

    def __init__(
        self,
        mcp: NexusMcpServer,
        host: str = "127.0.0.1",
        port: int = 8765,
        auth_token: str | None = None,
    ) -> None:
        self.mcp = mcp
        self.host = host
        self.port = port
        self.auth_token = auth_token
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        actual_port = int(self._server.sockets[0].getsockname()[1])
        self.port = actual_port
        return actual_port

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            lines = raw_hdr.decode("latin-1").split("\r\n")
            req_line = lines[0].split()
            if len(req_line) < 2:
                writer.write(_http_response(400, "Bad Request", b'{"error":"bad request"}'))
                await writer.drain()
                return
            method, path = req_line[0], req_line[1].split("?", 1)[0]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            # DNS rebinding guard for loopback servers
            host_hdr = headers.get("host", "").split(":", 1)[0].strip("[]").lower()
            if self.host in _ALLOWED_HOSTS and host_hdr and host_hdr not in _ALLOWED_HOSTS:
                writer.write(_http_response(403, "Forbidden", b'{"error":"forbidden host header"}'))
                await writer.drain()
                return

            if self.auth_token:
                expected = f"Bearer {self.auth_token}"
                if headers.get("authorization") != expected:
                    writer.write(_http_response(401, "Unauthorized", b'{"error":"unauthorized"}'))
                    await writer.drain()
                    return

            if method == "GET" and path == "/health":
                body = json.dumps({"ok": True, "transport": "streamable-http", "devices": len(self.mcp.manager.list_sessions())}).encode("utf-8")
                writer.write(_http_response(200, "OK", body))
                await writer.drain()
                return

            if method == "POST" and path == "/mcp":
                length = int(headers.get("content-length", "0"))
                if length > 4 * 1024 * 1024:
                    writer.write(_http_response(413, "Payload Too Large", b'{"error":"payload too large"}'))
                    await writer.drain()
                    return
                body_raw = await asyncio.wait_for(reader.readexactly(length), timeout=10.0) if length > 0 else b"{}"
                msg: Any = json.loads(body_raw.decode("utf-8"))
                resp = await self.mcp.handle_request(msg)
                sid = headers.get("mcp-session-id") or uuid.uuid4().hex
                if resp is None:
                    writer.write(_http_response(202, "Accepted", b"", extra_headers={"Mcp-Session-Id": sid}))
                else:
                    payload = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    writer.write(_http_response(200, "OK", payload, extra_headers={"Mcp-Session-Id": sid}))
                await writer.drain()
                return

            writer.write(_http_response(404, "Not Found", b'{"error":"not found"}'))
            await writer.drain()
        except Exception as exc:
            err = json.dumps({"error": str(exc)}).encode("utf-8")
            try:
                writer.write(_http_response(500, "Internal Server Error", err))
                await writer.drain()
            except OSError:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
