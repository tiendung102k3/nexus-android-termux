/**
 * Node.js Supervisor for Termux ARM64 (`npm start` / `python3 -m nexus_engine up`).
 * Launches the Python Streamable HTTP MCP Server and the optional Node.js Web Dashboard
 * together with clean signal handling.
 */

import { spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

const MCP_HOST = process.env.NEXUS_MCP_HOST || "127.0.0.1";
const MCP_PORT = process.env.NEXUS_MCP_PORT || "8765";
const DASH_HOST = process.env.NEXUS_DASH_HOST || "127.0.0.1";
const DASH_PORT = process.env.NEXUS_DASH_PORT || "8780";
const PYTHON_BIN = process.env.NEXUS_PYTHON || "python3";

const children = [];
let shuttingDown = false;

function shutdown(code = 0) {
  if (shuttingDown) return;
  shuttingDown = true;
  for (const child of children) {
    if (!child.killed) {
      child.kill("SIGTERM");
    }
  }
  setTimeout(() => process.exit(code), 300);
}

const mcpProc = spawn(
  PYTHON_BIN,
  ["-m", "nexus_engine", "serve-http", "--host", MCP_HOST, "--port", MCP_PORT],
  { cwd: ROOT, stdio: "inherit", env: process.env }
);
children.push(mcpProc);

const dashProc = spawn(
  process.execPath,
  [path.join(ROOT, "dashboard", "server.mjs")],
  {
    cwd: ROOT,
    stdio: "inherit",
    env: {
      ...process.env,
      NEXUS_DASH_HOST: DASH_HOST,
      NEXUS_DASH_PORT: DASH_PORT,
      NEXUS_MCP_URL: `http://${MCP_HOST}:${MCP_PORT}/mcp`,
    },
  }
);
children.push(dashProc);

mcpProc.on("exit", (code) => {
  if (!shuttingDown) shutdown(code ?? 1);
});
dashProc.on("exit", (code) => {
  if (!shuttingDown) shutdown(code ?? 1);
});

process.on("SIGINT", () => shutdown(0));
process.on("SIGTERM", () => shutdown(0));
