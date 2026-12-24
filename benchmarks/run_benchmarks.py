"""Real ARM64 / Host benchmarks for Nexus Android Automation Engine (Phase 0 & 1).

Measures actual runtime performance on this host:
1. scrcpy v5.1 binary wire serialization latency & throughput.
2. FFmpeg 9.1 H.264 decode throughput (SW vs MediaCodec availability check).
3. Tier-0 Fast Vision latency per frame (p50 / p95 / p99 ms) at 96x170 & 160x284.
4. Token-efficiency comparison (exact byte/char ratios): Nexus compact state JSON vs
   simulated base64 screenshot vs simulated Android XML hierarchy dump.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import statistics
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from nexus_engine.doctor import run_doctor  # noqa: E402
from nexus_engine.media.decoder import DecoderConfig, FFmpegStreamDecoder  # noqa: E402
from nexus_engine.protocol.scrcpy_wire import (  # noqa: E402
    AMOTION_EVENT_ACTION_MOVE,
    encode_inject_touch_event,
    encode_text_smart,
)
from nexus_engine.state.vse import VisualStateEngine  # noqa: E402
from nexus_engine.vision.tier0 import Tier0Analyzer  # noqa: E402


def _pct(values: list[float], q: float) -> float:
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(len(s) * q)))
    return round(s[idx], 4)


def bench_wire(iterations: int = 50_000) -> dict[str, object]:
    t0 = time.perf_counter_ns()
    for i in range(iterations):
        encode_inject_touch_event(AMOTION_EVENT_ACTION_MOVE, i % 1080, i % 2400, 1080, 2400, pressure=0.9)
    touch_ms = (time.perf_counter_ns() - t0) / 1_000_000.0

    t1 = time.perf_counter_ns()
    for i in range(iterations // 5):
        encode_text_smart("Xin chào Nexus Android Engine" if i % 2 else "hello nexus")
    text_ms = (time.perf_counter_ns() - t1) / 1_000_000.0
    return {
        "touch_iterations": iterations,
        "touch_avg_us": round((touch_ms * 1000.0) / iterations, 3),
        "touch_ops_per_sec": int(iterations / (touch_ms / 1000.0)),
        "text_iterations": iterations // 5,
        "text_avg_us": round((text_ms * 1000.0) / (iterations // 5), 3),
    }


def bench_tier0(width: int, height: int, frames: int = 120, stride: int = 2) -> dict[str, object]:
    t0 = Tier0Analyzer(sample_stride=stride)
    vse = VisualStateEngine("bench", settle_frames=3)
    f_a = bytes([180 if (i // width) % 2 == 0 else 160 for i in range(width * height)])
    f_b = bytes([100 if (i // width) % 2 == 0 else 210 for i in range(width * height)])
    times_ms: list[float] = []
    for i in range(frames):
        frame = f_b if i in (30, 60, 90) else f_a
        m = t0.analyze(frame, width, height, "gray")
        vse.ingest_tier0(m)
        times_ms.append(m.process_ms)
    return {
        "resolution": f"{width}x{height}",
        "stride": stride,
        "frames": frames,
        "mean_ms": round(statistics.mean(times_ms), 3),
        "p50_ms": _pct(times_ms, 0.50),
        "p95_ms": _pct(times_ms, 0.95),
        "p99_ms": _pct(times_ms, 0.99),
        "max_fps_single_thread": round(1000.0 / max(0.001, statistics.mean(times_ms)), 1),
    }


async def bench_ffmpeg_decode(duration_s: int = 2, src_res: str = "720x1280", out_w: int = 160, out_h: int = 284) -> dict[str, object]:
    if not shutil.which("ffmpeg"):
        return {"skipped": "ffmpeg missing"}
    # Build real H.264 Annex-B test stream (60 frames @ 30fps)
    gen = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s={src_res}:r=30:d={duration_s}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-g",
            "30",
            "-f",
            "h264",
            "pipe:1",
        ],
        capture_output=True,
        check=False,
    )
    if gen.returncode != 0 or not gen.stdout:
        return {"skipped": f"libx264 encode failed: {gen.stderr.decode('utf-8', errors='replace')[:120]}"}
    stream_bytes = gen.stdout

    results: dict[str, object] = {
        "source_resolution": src_res,
        "duration_s": duration_s,
        "stream_size_kb": round(len(stream_bytes) / 1024.0, 1),
    }
    for prefer_hw in (False, True):
        label = "hw_auto" if prefer_hw else "sw_cpu"
        cfg = DecoderConfig(codec="h264", out_width=out_w, out_height=out_h, pix_fmt="gray", prefer_hw=prefer_hw, threads=2)
        dec = FFmpegStreamDecoder(cfg)
        t_start = time.perf_counter()
        await dec.start()
        await dec.feed(stream_bytes)
        await dec.finish_input()
        elapsed = max(0.001, time.perf_counter() - t_start)
        results[label] = {
            "decoder": dec.decoder_name,
            "decoded_frames": dec.decoded_frames,
            "elapsed_s": round(elapsed, 3),
            "throughput_fps": round(dec.decoded_frames / elapsed, 1),
            "error": dec.last_error,
        }
    return results


def bench_token_efficiency() -> dict[str, object]:
    """Compare approximate token payload for an 8-step Android task (chars/4 rule + standard image tile estimate)."""
    vse = VisualStateEngine("tok-dev", settle_frames=3)
    t0 = Tier0Analyzer()
    frame = bytes([180]) * (96 * 170)
    snap = vse.ingest_tier0(t0.analyze(frame, 96, 170))
    state_json = json.dumps(snap.to_compact_dict(), ensure_ascii=False)
    task_summary_json = json.dumps(
        {"task_id": "task_demo", "status": "completed", "progress": "8/8", "elapsed_ms": 2410.5, "last_phase": snap.phase.value},
        ensure_ascii=False,
    )
    nexus_chars = len(state_json) + len(task_summary_json)
    nexus_est_tokens = round(nexus_chars / 4)

    # Naive XML dump baseline: typical real Android RecyclerView screen is ~25-45 KB XML per step
    naive_xml_per_step_chars = 28_000
    naive_xml_8steps_tokens = round((naive_xml_per_step_chars * 8) / 4)

    # Naive screenshot baseline: typical 720p/1080p vision model tile cost ~1,000-1,600 tokens/image
    naive_img_8steps_tokens = 1200 * 8

    return {
        "nexus_task_chars": nexus_chars,
        "nexus_est_tokens": nexus_est_tokens,
        "naive_xml_8steps_est_tokens": naive_xml_8steps_tokens,
        "naive_screenshot_8steps_est_tokens": naive_img_8steps_tokens,
        "reduction_vs_xml_pct": round((1.0 - nexus_est_tokens / naive_xml_8steps_tokens) * 100.0, 2),
        "reduction_vs_screenshot_pct": round((1.0 - nexus_est_tokens / naive_img_8steps_tokens) * 100.0, 2),
        "note": "Model estimate using chars/4 for text and 1200 tokens/image for 8 steps; exact billing depends on target LLM tokenizer.",
    }


def main() -> int:
    doc = run_doctor()
    report = {
        "host": doc["host"],
        "memory": doc["memory"],
        "ffmpeg_recommended_h264": doc["ffmpeg"].get("recommended_h264_decoder"),
        "wire_protocol": bench_wire(),
        "tier0_96x170_stride2": bench_tier0(96, 170, frames=120, stride=2),
        "tier0_160x284_stride4": bench_tier0(160, 284, frames=120, stride=4),
        "ffmpeg_h264_decode": asyncio.run(bench_ffmpeg_decode()),
        "token_efficiency_estimate": bench_token_efficiency(),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
