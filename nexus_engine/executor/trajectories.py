"""Human-like curved swipe & easing trajectory generators."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TouchPoint:
    x: int
    y: int
    pressure: float
    delay_ms: float


def _ease_in_out_cubic(t: float) -> float:
    if t < 0.5:
        return 4.0 * t * t * t
    return 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0


def build_swipe_trajectory(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    duration_ms: int = 260,
    steps: int = 16,
    curve_offset_px: float = 0.0,
) -> list[TouchPoint]:
    """Generate eased quadratic-Bezier touch points between (x0, y0) and (x1, y1)."""
    steps = max(2, steps)
    dx = x1 - x0
    dy = y1 - y0
    dist = math.hypot(dx, dy) or 1.0
    # Normal vector for subtle natural arc
    nx = -dy / dist
    ny = dx / dist
    cx = (x0 + x1) * 0.5 + nx * curve_offset_px
    cy = (y0 + y1) * 0.5 + ny * curve_offset_px

    step_delay = max(4.0, duration_ms / steps)
    pts: list[TouchPoint] = []
    for i in range(steps + 1):
        t_raw = i / steps
        t = _ease_in_out_cubic(t_raw)
        inv = 1.0 - t
        bx = inv * inv * x0 + 2.0 * inv * t * cx + t * t * x1
        by = inv * inv * y0 + 2.0 * inv * t * cy + t * t * y1
        pressure = 0.85 if i in (0, steps) else 1.0
        pts.append(TouchPoint(x=round(bx), y=round(by), pressure=pressure, delay_ms=0.0 if i == 0 else step_delay))
    return pts
