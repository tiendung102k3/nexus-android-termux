/**
 * Nexus Optional Web Dashboard (Zero-Dependency Node.js ESM).
 *
 * Designed specifically for lightweight Termux ARM64 (Python + Node.js stack)
 * and cross-platform desktop use. Connects over HTTP JSON-RPC to the Python/Rust
 * MCP Streamable HTTP server (`NEXUS_MCP_URL`). Completely optional — MCP never
 * requires this process to run.
 */

import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PUBLIC_DIR = path.join(__dirname, "public");

const HOST = process.env.NEXUS_DASH_HOST || "127.0.0.1";
const PORT = Number(process.env.NEXUS_DASH_PORT || 8780);
const MCP_URL = process.env.NEXUS_MCP_URL || "http://127.0.0.1:8765/mcp";
const MCP_AUTH = process.env.NEXUS_AUTH_TOKEN || "";

let rpcId = 1;
const ALLOWED_HOSTS = new Set(["127.0.0.1", "localhost", "::1"]);

async function callMcpTool(name, args = {}) {
  const headers = { "Content-Type": "application/json" };
  if (MCP_AUTH) headers.Authorization = `Bearer ${MCP_AUTH}`;
  const body = JSON.stringify({
    jsonrpc: "2.0",
    id: rpcId++,
    method: "tools/call",
    params: { name, arguments: args },
  });
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 3000);
  try {
    const res = await fetch(MCP_URL, { method: "POST", headers, body, signal: ctrl.signal });
    if (!res.ok) {
      return { ok: false, error: `MCP HTTP ${res.status}` };
    }
    const json = await res.json();
    if (json.error) {
      return { ok: false, error: json.error.message || "MCP error" };
    }
    const text = json?.result?.content?.[0]?.text || "{}";
    return { ok: !json?.result?.isError, data: JSON.parse(text) };
  } catch (err) {
    return { ok: false, error: err?.name === "AbortError" ? "MCP timeout" : String(err?.message || err) };
  } finally {
    clearTimeout(timer);
  }
}

function sendJson(res, status, payload) {
  const body = Buffer.from(JSON.stringify(payload));
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": body.length,
    "Cache-Control": "no-store",
  });
  res.end(body);
}

async function readBodyJson(req) {
  const chunks = [];
  let total = 0;
  for await (const chunk of req) {
    total += chunk.length;
    if (total > 1024 * 1024) throw new Error("Body too large");
    chunks.push(chunk);
  }
  return chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {};
}

async function collectOverview() {
  const [devicesRes, metricsRes] = await Promise.all([
    callMcpTool("device_list"),
    callMcpTool("metrics_get"),
  ]);
  const mcpOnline = devicesRes.ok || metricsRes.ok;
  return {
    ts: new Date().toISOString(),
    dashboard_runtime: `node/${process.version}`,
    mcp_url: MCP_URL,
    mcp_online: mcpOnline,
    devices: devicesRes.ok ? devicesRes.data : null,
    metrics: metricsRes.ok ? metricsRes.data : null,
    error: mcpOnline ? null : devicesRes.error || metricsRes.error || "MCP offline",
  };
}

function handleSse(req, res) {
  res.writeHead(200, {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache",
    Connection: "keep-alive",
  });
  res.write(": nexus-dashboard-stream\n\n");
  let closed = false;
  const push = async () => {
    if (closed) return;
    const overview = await collectOverview();
    if (!closed) {
      res.write(`event: telemetry\ndata: ${JSON.stringify(overview)}\n\n`);
    }
  };
  push();
  const interval = setInterval(push, 2000);
  req.on("close", () => {
    closed = true;
    clearInterval(interval);
  });
}

const server = http.createServer(async (req, res) => {
  try {
    const rawHost = String(req.headers.host || "").split(":")[0].replace(/^\[|\]$/g, "").toLowerCase();
    if (ALLOWED_HOSTS.has(HOST) && rawHost && !ALLOWED_HOSTS.has(rawHost)) {
      return sendJson(res, 403, { error: "Forbidden host header" });
    }
    const url = new URL(req.url || "/", `http://${HOST}:${PORT}`);
    const p = url.pathname;

    if (req.method === "GET" && p === "/api/health") {
      return sendJson(res, 200, {
        ok: true,
        service: "nexus-dashboard",
        runtime: `node/${process.version}`,
        mcp_url: MCP_URL,
        optional: true,
      });
    }
    if (req.method === "GET" && p === "/api/overview") {
      return sendJson(res, 200, await collectOverview());
    }
    if (req.method === "GET" && p === "/api/doctor") {
      const r = await callMcpTool("nexus_doctor");
      return sendJson(res, r.ok ? 200 : 503, r);
    }
    if (req.method === "GET" && p === "/api/events") {
      return handleSse(req, res);
    }
    if (req.method === "POST" && p === "/api/tool") {
      const body = await readBodyJson(req);
      const allowedTools = new Set([
        "device_register",
        "device_disconnect",
        "stream_start",
        "stream_stop",
        "observe_state",
        "observe_elements",
        "observe_snapshot",
        "task_pause",
        "task_resume",
        "task_cancel",
        "stream_configure",
      ]);
      if (!allowedTools.has(body.name)) {
        return sendJson(res, 400, { ok: false, error: `Tool not permitted via dashboard: ${body.name}` });
      }
      const r = await callMcpTool(body.name, body.arguments || {});
      return sendJson(res, r.ok ? 200 : 502, r);
    }

    if (req.method === "GET" && (p === "/" || p === "/index.html")) {
      const htmlPath = path.join(PUBLIC_DIR, "index.html");
      const html = fs.readFileSync(htmlPath);
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Content-Length": html.length });
      return res.end(html);
    }

    sendJson(res, 404, { error: "Not found" });
  } catch (err) {
    sendJson(res, 500, { error: String(err?.message || err) });
  }
});

server.listen(PORT, HOST, () => {
  console.log(`Nexus Optional Dashboard listening on http://${HOST}:${PORT} (MCP -> ${MCP_URL})`);
});

process.on("SIGTERM", () => server.close(() => process.exit(0)));
process.on("SIGINT", () => server.close(() => process.exit(0)));
