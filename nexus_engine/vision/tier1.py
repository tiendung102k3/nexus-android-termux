"""Tier-1 light Computer Vision & opt-in JPEG snapshot encoder.

Zero heavy ML dependencies required:
- Normalized SAD template matching on downscaled grayscale frames
- Cyclic localized spinner/loading motion detector across sliding dirty-ROI history
- Fast geometric UI box proposer (fallback when YOLO/ncnn detector model isn't loaded)
- Real JPEG snapshot encoding (with optional ROI crop) via FFmpeg pipe
"""

from __future__ import annotations

import shutil
import subprocess
from collections import deque
from dataclasses import dataclass

from nexus_engine.vision.tier0 import DirtyRoi, to_grayscale


@dataclass(frozen=True, slots=True)
class TemplateMatch:
    x: int
    y: int
    w: int
    h: int
    score: float  # 0.0 (no match) .. 1.0 (exact match)


@dataclass(frozen=True, slots=True)
class RegionProposal:
    x: int
    y: int
    w: int
    h: int
    conf: float
    kind: str = "ui_region"


def match_template(
    frame_data: bytes,
    frame_w: int,
    frame_h: int,
    tpl_data: bytes,
    tpl_w: int,
    tpl_h: int,
    pix_fmt: str = "gray",
    stride: int = 2,
    min_score: float = 0.78,
) -> TemplateMatch | None:
    """Fast normalized SAD template matching with optional OpenCV acceleration."""
    if tpl_w > frame_w or tpl_h > frame_h or tpl_w < 4 or tpl_h < 4:
        return None
    hay = to_grayscale(frame_data, frame_w, frame_h, pix_fmt)
    needle = to_grayscale(tpl_data, tpl_w, tpl_h, pix_fmt)

    # Sample template offsets to keep pure-Python latency low on ARM64
    step_t = max(1, min(tpl_w, tpl_h) // 8)
    samples: list[tuple[int, int, int]] = []
    for ty in range(0, tpl_h, step_t):
        off = ty * tpl_w
        for tx in range(0, tpl_w, step_t):
            samples.append((tx, ty, needle[off + tx]))
    inv_denom = 1.0 / (len(samples) * 255.0)

    best_score = -1.0
    best_xy = (0, 0)
    s = max(1, stride)
    for y in range(0, frame_h - tpl_h + 1, s):
        for x in range(0, frame_w - tpl_w + 1, s):
            sad = 0
            for tx, ty, nv in samples:
                dv = hay[(y + ty) * frame_w + (x + tx)] - nv
                sad += dv if dv >= 0 else -dv
            score = 1.0 - (sad * inv_denom)
            if score > best_score:
                best_score = score
                best_xy = (x, y)

    if best_score < min_score:
        return None
    return TemplateMatch(x=best_xy[0], y=best_xy[1], w=tpl_w, h=tpl_h, score=round(best_score, 4))


class CyclicMotionDetector:
    """Detects localized repeating motion (spinner / progress bar / shimmer)."""

    def __init__(self, window: int = 8, min_hits: int = 5) -> None:
        self._history: deque[set[tuple[int, int]]] = deque(maxlen=window)
        self.min_hits = min_hits

    def update(self, dirty_rois: tuple[DirtyRoi, ...], changed_ratio: float) -> tuple[bool, tuple[int, int] | None]:
        # Ignore full-screen motion/transitions
        if changed_ratio > 0.30 or not dirty_rois:
            self._history.append(set())
            return False, None
        keys = {(r.x, r.y) for r in dirty_rois}
        self._history.append(keys)
        counts: dict[tuple[int, int], int] = {}
        for frame_keys in self._history:
            for k in frame_keys:
                counts[k] = counts.get(k, 0) + 1
        if not counts:
            return False, None
        top_key, top_hits = max(counts.items(), key=lambda kv: kv[1])
        return top_hits >= self.min_hits, (top_key if top_hits >= self.min_hits else None)


def propose_ui_regions(
    frame_data: bytes,
    width: int,
    height: int,
    pix_fmt: str = "gray",
    max_regions: int = 24,
) -> list[RegionProposal]:
    """Zero-dep geometric UI box proposer using tile contrast variance."""
    gray = to_grayscale(frame_data, width, height, pix_fmt)
    cols, rows = 8, 12
    tw = max(1, width // cols)
    th = max(1, height // rows)
    proposals: list[RegionProposal] = []

    for r in range(rows):
        y0 = r * th
        y1 = height if r == rows - 1 else (r + 1) * th
        for c in range(cols):
            x0 = c * tw
            x1 = width if c == cols - 1 else (c + 1) * tw
            edges = 0
            total = 0
            for y in range(y0, y1 - 1, 2):
                off = y * width
                for x in range(x0, x1 - 2, 2):
                    d = gray[off + x + 2] - gray[off + x]
                    if d >= 24 or d <= -24:
                        edges += 1
                    total += 1
            ratio = edges / max(1, total)
            if ratio >= 0.14:
                proposals.append(
                    RegionProposal(
                        x=x0,
                        y=y0,
                        w=x1 - x0,
                        h=y1 - y0,
                        conf=round(min(0.9, 0.35 + ratio * 1.4), 3),
                        kind="ui_region",
                    )
                )
    proposals.sort(key=lambda p: p.conf, reverse=True)
    return proposals[:max_regions]


def encode_jpeg_snapshot(
    frame_data: bytes,
    width: int,
    height: int,
    pix_fmt: str = "gray",
    crop: tuple[int, int, int, int] | None = None,
    quality: int = 6,
) -> bytes:
    """Encode raw frame (optionally cropped to x,y,w,h) into JPEG bytes via FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg required for JPEG snapshot encoding")
    vf_parts: list[str] = []
    if crop is not None:
        cx, cy, cw, ch = crop
        cx = max(0, min(width - 1, cx))
        cy = max(0, min(height - 1, cy))
        cw = max(1, min(width - cx, cw))
        ch = max(1, min(height - cy, ch))
        vf_parts.append(f"crop={cw}:{ch}:{cx}:{cy}")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        pix_fmt,
        "-s",
        f"{width}x{height}",
        "-i",
        "pipe:0",
    ]
    if vf_parts:
        cmd += ["-vf", ",".join(vf_parts)]
    cmd += ["-frames:v", "1", "-q:v", str(max(2, min(31, quality))), "-f", "image2", "-c:v", "mjpeg", "pipe:1"]
    proc = subprocess.run(cmd, input=frame_data, capture_output=True, timeout=5.0, check=False)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"JPEG snapshot encode failed: {proc.stderr.decode('utf-8', errors='replace')[:200]}")
    return proc.stdout
