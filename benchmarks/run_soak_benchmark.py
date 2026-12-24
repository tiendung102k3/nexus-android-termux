"""Multi-device soak & event-driven tier-ratio benchmark on real host."""

from __future__ import annotations

import asyncio
import json
import pathlib
import resource
import statistics
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from nexus_engine.device.manager import DeviceManager  # noqa: E402


async def run_soak(num_devices: int = 3, frames_per_device: int = 120, width: int = 96, height: int = 170) -> dict[str, object]:
    mgr = DeviceManager()
    sessions = [mgr.register_session(f"dev-{i}") for i in range(num_devices)]

    # Build 3 distinct synthetic frames: idle A, idle A with small change, full transition B
    f_idle = bytes([190 if (i // width) % 2 == 0 else 175 for i in range(width * height)])
    f_trans = bytearray([60]) * (width * height)
    for y in range(25, 130):
        for x in range(15, 80):
            f_trans[y * width + x] = 240 if (x // 5) % 2 == 0 else 80
    f_trans_b = bytes(f_trans)

    rss_before_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    latencies_ms: list[float] = []
    t_start = time.perf_counter()

    # Run concurrent device streams
    async def _drive(s_idx: int) -> None:
        s = sessions[s_idx]
        for f_i in range(frames_per_device):
            # Only 3 major screen transitions per 120 frames (~2.5%) — realistic interactive app cadence
            frame = f_trans_b if f_i in (0, 40, 80) else f_idle
            t0 = time.perf_counter_ns()
            await s.ingest_raw_frame(width, height, "gray", frame)
            latencies_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    await asyncio.gather(*(_drive(i) for i in range(num_devices)))
    elapsed_s = time.perf_counter() - t_start
    rss_after_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    t0_total = sum(s.tier0_runs for s in sessions)
    t2_total = sum(s.tier2_runs for s in sessions)
    latencies_ms.sort()
    p50 = latencies_ms[len(latencies_ms) // 2]
    p95 = latencies_ms[int(len(latencies_ms) * 0.95)]
    p99 = latencies_ms[min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.99))]

    return {
        "devices": num_devices,
        "frames_per_device": frames_per_device,
        "total_frames": t0_total,
        "elapsed_s": round(elapsed_s, 3),
        "aggregate_fps": round(t0_total / max(0.001, elapsed_s), 1),
        "frame_pipeline_ms": {
            "mean": round(statistics.mean(latencies_ms), 3),
            "p50": round(p50, 3),
            "p95": round(p95, 3),
            "p99": round(p99, 3),
        },
        "tier_trigger_stats": {
            "tier0_runs": t0_total,
            "tier2_runs": t2_total,
            "tier2_trigger_rate_pct": round((t2_total / max(1, t0_total)) * 100.0, 2),
            "heavy_frames_skipped_pct": round((1.0 - t2_total / max(1, t0_total)) * 100.0, 2),
        },
        "peak_rss_mb": {
            "before": round(rss_before_kb / 1024.0, 2),
            "after": round(rss_after_kb / 1024.0, 2),
            "delta": round((rss_after_kb - rss_before_kb) / 1024.0, 2),
        },
    }


def main() -> int:
    res = asyncio.run(run_soak())
    print(json.dumps(res, indent=2))
    out_path = ROOT / "benchmarks" / "soak_results_android_arm64.json"
    out_path.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
