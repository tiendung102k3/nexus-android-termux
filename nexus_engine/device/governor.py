"""Termux Resource Governor: adapts stream FPS/resolution for RAM, thermal & battery."""

from __future__ import annotations

import pathlib
from dataclasses import dataclass
from typing import Any

from nexus_engine.device.termux_host import probe_memory, read_battery_status


@dataclass(frozen=True, slots=True)
class GovernorRecommendation:
    max_size: int
    max_fps: int
    bitrate: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_size": self.max_size,
            "max_fps": self.max_fps,
            "bitrate": self.bitrate,
            "reason": self.reason,
        }


def read_max_thermal_celsius() -> float | None:
    """Read Android/Linux thermal zones if accessible in sandbox."""
    base = pathlib.Path("/sys/class/thermal")
    if not base.is_dir():
        return None
    temps: list[float] = []
    for zone in sorted(base.glob("thermal_zone*/temp")):
        try:
            raw = zone.read_text(encoding="utf-8", errors="ignore").strip()
            if raw.lstrip("-").isdigit():
                val = int(raw)
                c = val / 1000.0 if val > 200 else float(val)
                if 5.0 <= c <= 120.0:
                    temps.append(c)
        except OSError:
            continue
    return round(max(temps), 1) if temps else None


class ResourceGovernor:
    """Assigns dynamic streaming budgets across active and idle devices on Termux."""

    def __init__(
        self,
        thermal_warn_c: float = 44.0,
        thermal_crit_c: float = 53.0,
        low_ram_mb: float = 1000.0,
        low_battery_pct: int = 20,
    ) -> None:
        self.thermal_warn_c = thermal_warn_c
        self.thermal_crit_c = thermal_crit_c
        self.low_ram_mb = low_ram_mb
        self.low_battery_pct = low_battery_pct

    def recommend(self, is_active_task: bool, managed_device_count: int = 1) -> GovernorRecommendation:
        temp_c = read_max_thermal_celsius()
        mem = probe_memory()
        avail_mb = mem.get("available_mb")
        bat = read_battery_status()

        if temp_c is not None and temp_c >= self.thermal_crit_c:
            return GovernorRecommendation(540, 10, 1_500_000, f"thermal_critical_{temp_c}C")

        if bat.percentage is not None and bat.percentage <= self.low_battery_pct and not bat.charging:
            return GovernorRecommendation(540, 12, 1_500_000, f"low_battery_{bat.percentage}pct")

        if not is_active_task:
            return GovernorRecommendation(540, 8, 1_200_000, "idle_background_profile")

        if (temp_c is not None and temp_c >= self.thermal_warn_c) or (
            avail_mb is not None and avail_mb < self.low_ram_mb
        ):
            return GovernorRecommendation(720, 20, 2_500_000, "termux_constrained_ram_or_thermal")

        if managed_device_count >= 3:
            return GovernorRecommendation(720, 20, 2_500_000, "termux_multi_device_balance")

        return GovernorRecommendation(720, 30, 4_000_000, "termux_active_720p")

    def status(self) -> dict[str, Any]:
        return {
            "max_thermal_c": read_max_thermal_celsius(),
            "memory": probe_memory(),
            "battery": read_battery_status().to_dict(),
            "thermal_warn_c": self.thermal_warn_c,
            "thermal_crit_c": self.thermal_crit_c,
            "low_ram_mb": self.low_ram_mb,
            "low_battery_pct": self.low_battery_pct,
        }
