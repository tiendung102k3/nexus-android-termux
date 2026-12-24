"""Zero-dependency MCP stdio Server (JSON-RPC 2.0) with full Nexus toolset."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from nexus_engine import __version__
from nexus_engine.device.governor import ResourceGovernor
from nexus_engine.device.manager import DeviceManager
from nexus_engine.device.session import StreamProfile
from nexus_engine.doctor import run_doctor

SUPPORTED_PROTOCOL_VERSION = "2025-11-25"


def _tool_def(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required or [],
        },
    }


TOOLS: list[dict[str, Any]] = [
    _tool_def("nexus_doctor", "Probe host platform capabilities (OS, RAM, FFmpeg HW/SW decoders, ADB, IPC, scrcpy asset).", {}),
    _tool_def("metrics_get", "Return multi-device metrics, tier trigger counts, and thermal/RAM governor status.", {}),
    _tool_def("device_list", "List discovered ADB devices and managed Nexus sessions.", {}),
    _tool_def(
        "device_register",
        "Register a managed device session (USB/Wireless ADB serial).",
        {
            "device_id": {"type": "string"},
            "screen_width": {"type": "integer", "default": 1080},
            "screen_height": {"type": "integer", "default": 2400},
        },
        ["device_id"],
    ),
    _tool_def("device_connect_wifi", "Connect to a target Android device via Wireless ADB (host:port).", {"host_port": {"type": "string"}}, ["host_port"]),
    _tool_def("device_pair_wifi", "Pair with Android 11+ Wireless Debugging target.", {"host_port": {"type": "string"}, "code": {"type": "string"}}, ["host_port", "code"]),
    _tool_def("device_disconnect", "Disconnect Wireless ADB target and remove managed session.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def("device_health", "Return compact session metrics, ring buffer stats, and current UI phase.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def(
        "stream_start",
        "Start live scrcpy v5.1 video + control stream over ADB for a registered device.",
        {
            "device_id": {"type": "string"},
            "decoder_width": {"type": "integer", "default": 160},
            "decoder_height": {"type": "integer", "default": 284},
        },
        ["device_id"],
    ),
    _tool_def("stream_stop", "Stop active scrcpy v5.1 stream and clean up ADB forward.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def(
        "stream_configure",
        "Adjust stream resolution/FPS/bitrate profile (or auto-select via ResourceGovernor).",
        {
            "device_id": {"type": "string"},
            "max_size": {"type": "integer"},
            "max_fps": {"type": "integer"},
            "bitrate": {"type": "integer"},
            "auto_govern": {"type": "boolean", "default": False},
        },
        ["device_id"],
    ),
    _tool_def("observe_state", "Return compact Visual State Engine snapshot JSON (zero image tokens).", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def("observe_elements", "Return tracked & fused UI elements with ByteTrack IDs.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def(
        "observe_snapshot",
        "Explicit opt-in JPEG snapshot (supports optional ROI crop [x, y, w, h]). Never auto-sent on actions.",
        {
            "device_id": {"type": "string"},
            "crop": {"type": "array", "items": {"type": "integer"}},
            "quality": {"type": "integer", "default": 6},
        },
        ["device_id"],
    ),
    _tool_def(
        "observe_transitions",
        "Return recent UI phase transitions for a device.",
        {"device_id": {"type": "string"}, "limit": {"type": "integer", "default": 10}},
        ["device_id"],
    ),
    _tool_def(
        "ocr_region",
        "Run ROI-only OCR (RapidOCR desktop / Tesseract Termux).",
        {"device_id": {"type": "string"}, "roi": {"type": "array", "items": {"type": "integer"}}},
        ["device_id"],
    ),
    _tool_def(
        "query_ui_tree",
        "Lazy on-demand UIAutomator2 v3 semantic tree query with token-saving filters.",
        {"device_id": {"type": "string"}, "text_filter": {"type": "string"}, "resource_id_filter": {"type": "string"}},
        ["device_id"],
    ),
    _tool_def("input_tap", "Send low-latency scrcpy tap event.", {"device_id": {"type": "string"}, "x": {"type": "integer"}, "y": {"type": "integer"}}, ["device_id", "x", "y"]),
    _tool_def(
        "input_swipe",
        "Send natural eased Bezier swipe via scrcpy touch injection.",
        {
            "device_id": {"type": "string"},
            "x0": {"type": "integer"},
            "y0": {"type": "integer"},
            "x1": {"type": "integer"},
            "y1": {"type": "integer"},
            "duration_ms": {"type": "integer", "default": 260},
        },
        ["device_id", "x0", "y0", "x1", "y1"],
    ),
    _tool_def("input_text", "Type text (auto-routes ASCII->INJECT_TEXT, Unicode/Vietnamese->SET_CLIPBOARD paste).", {"device_id": {"type": "string"}, "text": {"type": "string"}}, ["device_id", "text"]),
    _tool_def("input_key", "Send Android KeyEvent keycode via scrcpy.", {"device_id": {"type": "string"}, "keycode": {"type": "integer"}}, ["device_id", "keycode"]),
    _tool_def("app_launch", "Launch Android app by package name via scrcpy START_APP.", {"device_id": {"type": "string"}, "package": {"type": "string"}}, ["device_id", "package"]),
    _tool_def(
        "task_run",
        "Start an autonomous Continuous Executor TaskSpec on a device.",
        {
            "device_id": {"type": "string"},
            "goal": {"type": "string"},
            "steps": {"type": "array", "items": {"type": "object"}},
        },
        ["device_id", "goal", "steps"],
    ),
    _tool_def("task_status", "Get task progress, status, and escalation packet (if waiting for AI).", {"device_id": {"type": "string"}, "task_id": {"type": "string"}}, ["device_id", "task_id"]),
    _tool_def("task_history", "List all tasks executed on a device.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def("task_pause", "Pause active task on device.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def("task_resume", "Resume paused task on device.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def("task_cancel", "Cancel active task on device.", {"device_id": {"type": "string"}}, ["device_id"]),
    _tool_def(
        "task_respond",
        "Respond to an Executor escalation (retry, skip, abort, override).",
        {
            "device_id": {"type": "string"},
            "decision": {"type": "string", "enum": ["retry", "skip", "abort", "override"]},
            "override_step": {"type": "object"},
        },
        ["device_id", "decision"],
    ),
    _tool_def("policy_get", "Return active SafetyPolicy settings.", {}),
    _tool_def(
        "policy_set",
        "Update SafetyPolicy flags.",
        {
            "allow_app_uninstall": {"type": "boolean"},
            "allow_payment_keywords": {"type": "boolean"},
            "stop_on_secure_blank": {"type": "boolean"},
            "max_retries_per_step": {"type": "integer"},
        },
    ),
]


class NexusMcpServer:
    def __init__(self, manager: DeviceManager | None = None, governor: ResourceGovernor | None = None) -> None:
        self.manager = manager or DeviceManager()
        self.governor = governor or ResourceGovernor()

    async def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if msg_id is None:
            return None

        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": SUPPORTED_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": "nexus-android-engine", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                name = str(params.get("name", ""))
                args = params.get("arguments") or {}
                payload, is_err = await self._call_tool(name, args)
                result = {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "isError": is_err,
                }
            elif method == "resources/list":
                resources = [
                    {"uri": "nexus://metrics/summary", "name": "Metrics Summary", "mimeType": "application/json"}
                ]
                for s in self.manager.list_sessions():
                    did = s["device_id"]
                    resources.append({"uri": f"nexus://devices/{did}/state", "name": f"Device {did} State", "mimeType": "application/json"})
                result = {"resources": resources}
            elif method == "resources/read":
                uri = str(params.get("uri", ""))
                data = self._read_resource(uri)
                result = {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, ensure_ascii=False)}]}
            else:
                return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": str(exc)}}

    def _read_resource(self, uri: str) -> dict[str, Any]:
        if uri == "nexus://metrics/summary":
            out = self.manager.metrics_summary()
            out["governor"] = self.governor.status()
            return out
        if uri.startswith("nexus://devices/") and uri.endswith("/state"):
            did = uri.removeprefix("nexus://devices/").removesuffix("/state")
            session = self.manager.get(did)
            if not session:
                raise KeyError(f"Unknown device: {did}")
            snap = session.vse.current
            return snap.to_compact_dict() if snap else {"device_id": did, "phase": "UNKNOWN"}
        raise KeyError(f"Unknown resource URI: {uri}")

    async def _call_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if name == "nexus_doctor":
            return run_doctor(), False
        if name == "metrics_get":
            out = self.manager.metrics_summary()
            out["governor"] = self.governor.status()
            return out, False
        if name == "device_list":
            adb_info = await self.manager.discover_adb()
            return {"sessions": self.manager.list_sessions(), "adb": adb_info}, False
        if name == "device_register":
            s = self.manager.register_session(
                str(args["device_id"]),
                int(args.get("screen_width", 1080)),
                int(args.get("screen_height", 2400)),
            )
            return s.health(), False
        if name == "device_connect_wifi":
            msg = await self.manager.adb.connect_wireless(str(args["host_port"]))
            return {"ok": True, "message": msg}, False
        if name == "device_pair_wifi":
            msg = await self.manager.adb.pair_wireless(str(args["host_port"]), str(args["code"]))
            return {"ok": True, "message": msg}, False
        if name == "device_disconnect":
            did = str(args["device_id"])
            removed = self.manager.remove(did)
            return {"ok": removed, "device_id": did}, False
        if name == "policy_get":
            return self.manager.default_policy.to_dict(), False
        if name == "policy_set":
            p = self.manager.default_policy
            if "allow_app_uninstall" in args:
                p.allow_app_uninstall = bool(args["allow_app_uninstall"])
            if "allow_payment_keywords" in args:
                p.allow_payment_keywords = bool(args["allow_payment_keywords"])
            if "stop_on_secure_blank" in args:
                p.stop_on_secure_blank = bool(args["stop_on_secure_blank"])
            if "max_retries_per_step" in args:
                p.max_retries_per_step = max(0, int(args["max_retries_per_step"]))
            return p.to_dict(), False

        device_id = str(args.get("device_id", ""))
        session = self.manager.get(device_id)
        if not session:
            return {"error": f"Device session not registered: {device_id}"}, True

        if name == "device_health":
            return session.health(), False
        if name == "stream_start":
            res = await session.start_stream(int(args.get("decoder_width", 160)), int(args.get("decoder_height", 284)))
            return res, False
        if name == "stream_stop":
            return await session.stop_stream(), False
        if name == "stream_configure":
            if args.get("auto_govern"):
                active = any(t["status"] == "running" for t in session.executor.list_tasks())
                rec = self.governor.recommend(active, len(self.manager.list_sessions()))
                session.profile = StreamProfile(max_size=rec.max_size, max_fps=rec.max_fps, bitrate=rec.bitrate, codec=session.profile.codec)
                return {"profile": session.profile.to_dict(), "reason": rec.reason}, False
            if "max_size" in args:
                session.profile.max_size = int(args["max_size"])
            if "max_fps" in args:
                session.profile.max_fps = int(args["max_fps"])
            if "bitrate" in args:
                session.profile.bitrate = int(args["bitrate"])
            return {"profile": session.profile.to_dict(), "reason": "manual"}, False
        if name == "observe_state":
            snap = session.vse.current
            return (snap.to_compact_dict() if snap else {"device_id": device_id, "phase": "UNKNOWN"}), False
        if name == "observe_elements":
            return session.observe_elements(), False
        if name == "observe_snapshot":
            crop_raw = args.get("crop")
            crop = tuple(int(v) for v in crop_raw[:4]) if isinstance(crop_raw, list) and len(crop_raw) == 4 else None
            snap_res = session.snapshot_jpeg(crop=crop, quality=int(args.get("quality", 6)))  # type: ignore[arg-type]
            return snap_res, not snap_res.get("available", False)
        if name == "observe_transitions":
            return {"device_id": device_id, "transitions": session.vse.recent_transitions(int(args.get("limit", 10)))}, False
        if name == "ocr_region":
            roi_raw = args.get("roi")
            roi = tuple(int(v) for v in roi_raw[:4]) if isinstance(roi_raw, list) and len(roi_raw) == 4 else None
            res = session.ocr_region(roi=roi)  # type: ignore[arg-type]
            return res, not res.get("available", False)
        if name == "query_ui_tree":
            res = session.query_ui_tree(args.get("text_filter"), args.get("resource_id_filter"))
            return res, not res.get("available", False)
        if name == "input_tap":
            await session.tap(int(args["x"]), int(args["y"]))
            return {"ok": True, "action": "tap"}, False
        if name == "input_swipe":
            await session.swipe(int(args["x0"]), int(args["y0"]), int(args["x1"]), int(args["y1"]), int(args.get("duration_ms", 260)))
            return {"ok": True, "action": "swipe"}, False
        if name == "input_text":
            route = await session.type_text(str(args["text"]))
            return {"ok": True, "route": route}, False
        if name == "input_key":
            await session.press_key(int(args["keycode"]))
            return {"ok": True, "keycode": int(args["keycode"])}, False
        if name == "app_launch":
            await session.launch_app(str(args["package"]))
            return {"ok": True, "package": str(args["package"])}, False
        if name == "task_run":
            rec = session.executor.start_task(str(args["goal"]), list(args["steps"]))
            return rec.to_summary(), False
        if name == "task_status":
            rec = session.executor.get_task(str(args["task_id"]))
            if not rec:
                return {"error": f"Task not found: {args['task_id']}"}, True
            return rec.to_summary(), False
        if name == "task_history":
            return {"device_id": device_id, "tasks": session.executor.list_tasks()}, False
        if name == "task_pause":
            return {"ok": session.executor.pause()}, False
        if name == "task_resume":
            return {"ok": session.executor.resume()}, False
        if name == "task_cancel":
            return {"ok": session.executor.cancel()}, False
        if name == "task_respond":
            ok = session.executor.respond_escalation(str(args["decision"]), args.get("override_step"))
            return {"ok": ok}, not ok

        return {"error": f"Unknown tool: {name}"}, True

    async def serve_stdio(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()
                continue
            resp = await self.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
