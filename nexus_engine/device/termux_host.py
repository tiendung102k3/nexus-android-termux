"""Termux ARM64 host utilities: wake-lock, battery telemetry, and power hints."""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class BatteryStatus:
    percentage: int | None
    charging: bool | None
    status: str | None
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "percentage": self.percentage,
            "charging": self.charging,
            "status": self.status,
            "source": self.source,
        }


def probe_memory() -> dict[str, Any]:
    """Read host RAM stats from /proc/meminfo."""
    meminfo = pathlib.Path("/proc/meminfo")
    if meminfo.exists():
        data: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                key = parts[0].strip()
                val = parts[1].strip().split()[0]
                if val.isdigit():
                    data[key] = int(val)
        total_mb = round(data.get("MemTotal", 0) / 1024, 1)
        avail_mb = round(data.get("MemAvailable", data.get("MemFree", 0)) / 1024, 1)
        return {"total_mb": total_mb, "available_mb": avail_mb, "source": "/proc/meminfo"}
    return {"total_mb": None, "available_mb": None, "source": "unavailable"}


def read_battery_status() -> BatteryStatus:
    """Read battery state via sysfs or optional `termux-battery-status` CLI."""
    psu_root = pathlib.Path("/sys/class/power_supply")
    if psu_root.is_dir():
        for name in ("battery", "Battery", "bms"):
            bdir = psu_root / name
            cap_file = bdir / "capacity"
            if cap_file.exists():
                try:
                    pct = int(cap_file.read_text(encoding="utf-8", errors="ignore").strip())
                    st_file = bdir / "status"
                    st = st_file.read_text(encoding="utf-8", errors="ignore").strip() if st_file.exists() else None
                    charging = st.lower() in ("charging", "full") if st else None
                    return BatteryStatus(percentage=pct, charging=charging, status=st, source=str(bdir))
                except (OSError, ValueError):
                    pass

    termux_bat = shutil.which("termux-battery-status")
    if termux_bat:
        try:
            proc = subprocess.run([termux_bat], capture_output=True, text=True, timeout=2.5, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                pct = data.get("percentage")
                st = str(data.get("status", "")) or None
                plugged = str(data.get("plugged", "")).upper()
                charging = (plugged not in ("", "UNPLUGGED")) if plugged else None
                return BatteryStatus(
                    percentage=int(pct) if pct is not None else None,
                    charging=charging,
                    status=st,
                    source="termux-battery-status",
                )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    return BatteryStatus(percentage=None, charging=None, status=None, source="unavailable")


def set_wake_lock(enabled: bool) -> dict[str, Any]:
    """Acquire or release Termux CPU wake-lock when `termux-wake-lock` is installed."""
    cmd_name = "termux-wake-lock" if enabled else "termux-wake-unlock"
    exe = shutil.which(cmd_name)
    if not exe:
        return {"ok": False, "command": cmd_name, "reason": "not_installed"}
    try:
        proc = subprocess.run([exe], capture_output=True, text=True, timeout=3.0, check=False)
        return {
            "ok": proc.returncode == 0,
            "command": cmd_name,
            "stderr": proc.stderr.strip() or None,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "command": cmd_name, "reason": str(exc)}
