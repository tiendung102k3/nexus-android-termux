"""Termux ARM64 capability probe (`nexus doctor`)."""

from __future__ import annotations

import json
import os
import pathlib
import platform
import shutil
import subprocess
from typing import Any

from nexus_engine.device.termux_host import probe_memory, read_battery_status

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRCPY_MANIFEST = PROJECT_ROOT / "assets" / "scrcpy" / "manifest.json"


def _run_cmd(args: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return -1, str(exc)


def detect_host_os() -> dict[str, Any]:
    uname = platform.uname()
    prefix = os.environ.get("PREFIX", "")
    is_android = (
        "ANDROID_ROOT" in os.environ
        or pathlib.Path("/system/build.prop").exists()
        or "android" in uname.release.lower()
        or "com.termux" in prefix
        or "com.agy" in os.environ.get("HOME", "")
    )
    return {
        "edition": "termux-arm64",
        "system": uname.system,
        "machine": uname.machine,
        "release": uname.release,
        "is_android_host": is_android,
        "prefix": prefix or None,
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
    }


def probe_ffmpeg() -> dict[str, Any]:
    path = shutil.which("ffmpeg")
    if not path:
        return {"installed": False, "path": None, "version": None, "hwaccels": [], "decoders": []}

    _, ver_out = _run_cmd([path, "-version"])
    version_line = ver_out.splitlines()[0] if ver_out else "unknown"

    _, hw_out = _run_cmd([path, "-hide_banner", "-hwaccels"])
    hwaccels = [
        line.strip()
        for line in hw_out.splitlines()
        if line.strip() and not line.lower().startswith("hardware")
    ]

    _, dec_out = _run_cmd([path, "-hide_banner", "-decoders"])
    wanted = ("h264", "h264_mediacodec", "hevc", "hevc_mediacodec", "av1_mediacodec", "libdav1d")
    present = sorted({line.split()[1] for line in dec_out.splitlines() if len(line.split()) >= 2 and line.split()[1] in wanted})

    recommended_h264 = "h264"
    hw_notes: dict[str, str] = {}
    if "h264_mediacodec" in present:
        enc = subprocess.run(
            [
                path, "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:r=30:d=0.05",
                "-frames:v", "1", "-c:v", "libx264", "-preset", "ultrafast", "-f", "h264", "pipe:1",
            ],
            capture_output=True, timeout=5.0, check=False,
        )
        dec_p = subprocess.run(
            [path, "-hide_banner", "-loglevel", "error", "-c:v", "h264_mediacodec", "-f", "h264", "-i", "pipe:0", "-f", "null", "-"],
            input=enc.stdout, capture_output=True, timeout=5.0, check=False,
        )
        err_m = dec_p.stderr.decode("utf-8", errors="ignore").lower()
        if dec_p.returncode != 0 or "no java virtual machine" in err_m or "assertion" in err_m:
            hw_notes["h264_mediacodec"] = "unavailable_in_cli_no_jvm_fallback_to_sw_neon"
        else:
            recommended_h264 = "h264_mediacodec"

    return {
        "installed": True,
        "path": path,
        "version": version_line,
        "hwaccels": hwaccels,
        "decoders": present,
        "recommended_h264_decoder": recommended_h264,
        "hw_decoder_notes": hw_notes,
    }


def probe_tools() -> dict[str, Any]:
    tools: dict[str, Any] = {}
    for name in ("adb", "node", "npm", "tesseract", "termux-wake-lock", "termux-battery-status", "rish", "git"):
        tools[name] = shutil.which(name)
    if tools.get("node"):
        _, nv = _run_cmd([tools["node"], "-v"])
        tools["node_version"] = nv
    return tools


def probe_python_extras() -> dict[str, str | None]:
    extras: dict[str, str | None] = {}
    for mod in ("uiautomator2", "adbutils", "pytest"):
        try:
            m = __import__(mod)
            extras[mod] = str(getattr(m, "__version__", "installed"))
        except Exception:
            extras[mod] = None
    return extras


def probe_scrcpy_asset() -> dict[str, Any]:
    if not SCRCPY_MANIFEST.exists():
        return {"manifest_present": False}
    manifest = json.loads(SCRCPY_MANIFEST.read_text(encoding="utf-8"))
    server_path = SCRCPY_MANIFEST.parent / manifest["asset_name"]
    return {
        "manifest_present": True,
        "pinned_version": manifest["version"],
        "asset_path": str(server_path),
        "asset_downloaded": server_path.exists(),
        "asset_size_bytes": server_path.stat().st_size if server_path.exists() else 0,
        "expected_size_bytes": manifest["expected_size_bytes"],
    }


def probe_ipc() -> dict[str, Any]:
    prefix = os.environ.get("PREFIX", "")
    prefix_tmp = pathlib.Path(prefix) / "tmp" if prefix else pathlib.Path("/tmp")
    writable = prefix_tmp.is_dir() and os.access(prefix_tmp, os.W_OK)
    return {
        "prefix_tmp": str(prefix_tmp),
        "prefix_tmp_writable": writable,
        "recommended_frame_transport": f"file_mmap ({prefix_tmp}) or unix_socket",
    }


def run_doctor() -> dict[str, Any]:
    host = detect_host_os()
    mem = probe_memory()
    battery = read_battery_status().to_dict()
    ffmpeg = probe_ffmpeg()
    tools = probe_tools()
    extras = probe_python_extras()
    scrcpy = probe_scrcpy_asset()
    ipc = probe_ipc()

    warnings: list[str] = []
    if not tools.get("adb"):
        warnings.append("adb CLI missing (run `pkg install android-tools` to connect USB-OTG or Wireless ADB targets).")
    if not tools.get("node"):
        warnings.append("node missing (run `pkg install nodejs` to enable the optional Web Dashboard & `nexus up`).")
    if not scrcpy.get("asset_downloaded"):
        warnings.append(f"scrcpy-server v{scrcpy.get('pinned_version', '?')} not downloaded yet (run `python3 scripts/download_scrcpy_server.py`).")
    if not ffmpeg.get("installed"):
        warnings.append("ffmpeg missing (run `pkg install ffmpeg`).")
    if mem.get("available_mb") is not None and mem["available_mb"] < 1200:
        warnings.append(
            f"Low available RAM ({mem['available_mb']} MB). Keep stream profile at 720p @ 15-24fps and lazy u2-bridge."
        )

    return {
        "host": host,
        "memory": mem,
        "battery": battery,
        "ffmpeg": ffmpeg,
        "tools": tools,
        "python_extras": extras,
        "scrcpy_asset": scrcpy,
        "ipc": ipc,
        "warnings": warnings,
        "ready_for_core_mcp": bool(ffmpeg.get("installed")),
    }
