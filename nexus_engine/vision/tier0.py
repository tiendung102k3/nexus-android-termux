"""Tier-0 fast real-time vision analyzer (zero external dependencies).

Operates on compact grayscale frames (e.g., 160x284 or 96x170) to avoid running
heavy YOLO/OCR models on unchanged frames.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class DirtyRoi:
    x: int
    y: int
    w: int
    h: int
    mad: float


@dataclass(frozen=True, slots=True)
class Tier0Metrics:
    seq: int
    width: int
    height: int
    process_ms: float
    global_mad: float
    changed_tile_ratio: float
    dhash: int
    dhash_distance: int
    luma_mean: float
    luma_std: float
    is_blank_dark: bool
    dialog_scrim_score: float
    keyboard_band_score: float
    vertical_shift_px: int
    dirty_rois: tuple[DirtyRoi, ...] = field(default_factory=tuple)

    @property
    def dhash_hex(self) -> str:
        return f"{self.dhash:016x}"


def to_grayscale(data: bytes, width: int, height: int, pix_fmt: str) -> bytes:
    if pix_fmt == "gray":
        expected = width * height
        if len(data) != expected:
            raise ValueError(f"Expected {expected} gray bytes, got {len(data)}")
        return data
    if pix_fmt == "rgb24":
        expected = width * height * 3
        if len(data) != expected:
            raise ValueError(f"Expected {expected} rgb24 bytes, got {len(data)}")
        out = bytearray(width * height)
        for i in range(0, expected, 3):
            # Fast integer luma approximation: (77R + 150G + 29B) >> 8
            out[i // 3] = (77 * data[i] + 150 * data[i + 1] + 29 * data[i + 2]) >> 8
        return bytes(out)
    raise ValueError(f"Unsupported pix_fmt for Tier 0: {pix_fmt}")


def compute_dhash(gray: bytes, width: int, height: int) -> int:
    """Compute 64-bit difference hash on a 9x8 nearest-neighbor sample grid."""
    if width < 9 or height < 8:
        return 0
    bits = 0
    for gy in range(8):
        sy = (gy * (height - 1)) // 7
        row_off = sy * width
        prev = gray[row_off]
        for gx in range(1, 9):
            sx = (gx * (width - 1)) // 8
            cur = gray[row_off + sx]
            bits = (bits << 1) | (1 if cur > prev else 0)
            prev = cur
    return bits


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _row_profile(gray: bytes, width: int, height: int, step_x: int = 4) -> list[float]:
    prof: list[float] = []
    cols = range(0, width, step_x)
    inv_n = 1.0 / max(1, len(cols))
    for y in range(height):
        off = y * width
        s = 0
        for x in cols:
            s += gray[off + x]
        prof.append(s * inv_n)
    return prof


def _estimate_vertical_shift(prev_prof: list[float], cur_prof: list[float], max_shift: int = 24) -> int:
    """Estimate vertical scroll shift (in downscaled px) via 1D profile SAD matching."""
    n = len(cur_prof)
    if n < max_shift * 3 or len(prev_prof) != n:
        return 0
    # Crop middle 60% to avoid static status/nav bars biasing the estimate.
    lo = n // 5
    hi = n - n // 5
    best_shift = 0
    best_err = float("inf")
    zero_err = 0.0
    for dy in range(-max_shift, max_shift + 1, 2):
        err = 0.0
        cnt = 0
        for y in range(lo, hi, 2):
            py = y - dy
            if 0 <= py < n:
                d = cur_prof[y] - prev_prof[py]
                err += d if d >= 0 else -d
                cnt += 1
        avg = err / max(1, cnt)
        if dy == 0:
            zero_err = avg
        if avg < best_err:
            best_err = avg
            best_shift = dy
    # Require meaningful improvement over zero-shift to avoid false scroll on noise.
    if best_shift != 0 and best_err < zero_err * 0.65 and zero_err > 2.0:
        return best_shift
    return 0


class Tier0Analyzer:
    """Maintains lightweight previous-frame state for delta & layout heuristics."""

    def __init__(
        self,
        tile_cols: int = 8,
        tile_rows: int = 12,
        tile_mad_threshold: float = 6.0,
        blank_mean_threshold: float = 10.0,
        blank_std_threshold: float = 4.0,
        sample_stride: int = 2,
    ) -> None:
        self.tile_cols = tile_cols
        self.tile_rows = tile_rows
        self.tile_mad_threshold = tile_mad_threshold
        self.blank_mean_threshold = blank_mean_threshold
        self.blank_std_threshold = blank_std_threshold
        self.sample_stride = max(1, sample_stride)

        self._prev_gray: bytes | None = None
        self._prev_size: tuple[int, int] = (0, 0)
        self._prev_dhash: int = 0
        self._prev_profile: list[float] | None = None
        self._seq: int = 0

    def reset(self) -> None:
        self._prev_gray = None
        self._prev_size = (0, 0)
        self._prev_dhash = 0
        self._prev_profile = None

    def analyze(self, data: bytes, width: int, height: int, pix_fmt: str = "gray") -> Tier0Metrics:
        t0 = time.perf_counter_ns()
        self._seq += 1
        gray = to_grayscale(data, width, height, pix_fmt)

        # Global luminance mean & std (subsampled for speed)
        s = self.sample_stride
        luma_sum = 0
        luma_sq = 0
        count = 0
        for y in range(0, height, s):
            off = y * width
            for x in range(0, width, s):
                v = gray[off + x]
                luma_sum += v
                luma_sq += v * v
                count += 1
        mean = luma_sum / max(1, count)
        var = max(0.0, (luma_sq / max(1, count)) - mean * mean)
        std = math.sqrt(var)
        is_blank_dark = mean <= self.blank_mean_threshold and std <= self.blank_std_threshold

        # Perceptual hash
        dhash = compute_dhash(gray, width, height)

        # Outer-border dimmed scrim vs brighter center box heuristic (dialog/popup detection)
        dialog_score = self._compute_dialog_scrim_score(gray, width, height)

        # Bottom keyboard band heuristic (high horizontal transition density in lower 35%)
        keyboard_score = self._compute_keyboard_score(gray, width, height)

        # Diff against previous frame
        prof = _row_profile(gray, width, height)
        dirty_rois: list[DirtyRoi] = []
        global_mad = 0.0
        changed_ratio = 0.0
        dhash_dist = 0
        vertical_shift = 0

        if self._prev_gray is not None and self._prev_size == (width, height):
            prev = self._prev_gray
            dhash_dist = hamming_distance(self._prev_dhash, dhash)
            tw = max(1, width // self.tile_cols)
            th = max(1, height // self.tile_rows)
            total_mad = 0.0
            changed = 0
            total_tiles = self.tile_cols * self.tile_rows
            for tr in range(self.tile_rows):
                y0 = tr * th
                y1 = height if tr == self.tile_rows - 1 else (tr + 1) * th
                for tc in range(self.tile_cols):
                    x0 = tc * tw
                    x1 = width if tc == self.tile_cols - 1 else (tc + 1) * tw
                    t_sum = 0
                    t_cnt = 0
                    for y in range(y0, y1, s):
                        off = y * width
                        for x in range(x0, x1, s):
                            d = gray[off + x] - prev[off + x]
                            t_sum += d if d >= 0 else -d
                            t_cnt += 1
                    mad = t_sum / max(1, t_cnt)
                    total_mad += mad
                    if mad >= self.tile_mad_threshold:
                        changed += 1
                        dirty_rois.append(DirtyRoi(x=x0, y=y0, w=x1 - x0, h=y1 - y0, mad=round(mad, 2)))
            global_mad = total_mad / max(1, total_tiles)
            changed_ratio = changed / max(1, total_tiles)
            if self._prev_profile is not None and changed_ratio >= 0.20:
                vertical_shift = _estimate_vertical_shift(self._prev_profile, prof)
        else:
            # First frame triggers downstream evaluation.
            global_mad = 255.0
            changed_ratio = 1.0
            dhash_dist = 64

        self._prev_gray = gray
        self._prev_size = (width, height)
        self._prev_dhash = dhash
        self._prev_profile = prof

        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return Tier0Metrics(
            seq=self._seq,
            width=width,
            height=height,
            process_ms=round(elapsed_ms, 3),
            global_mad=round(global_mad, 3),
            changed_tile_ratio=round(changed_ratio, 3),
            dhash=dhash,
            dhash_distance=dhash_dist,
            luma_mean=round(mean, 2),
            luma_std=round(std, 2),
            is_blank_dark=is_blank_dark,
            dialog_scrim_score=round(dialog_score, 3),
            keyboard_band_score=round(keyboard_score, 3),
            vertical_shift_px=vertical_shift,
            dirty_rois=tuple(dirty_rois),
        )

    def _compute_dialog_scrim_score(self, gray: bytes, width: int, height: int) -> float:
        """Detect centered bright card over dimmed outer margins."""
        if width < 16 or height < 24:
            return 0.0
        s = self.sample_stride
        # Outer margin bands (top 12% and bottom 12%)
        m_h = max(2, height // 8)
        outer_sum = 0
        outer_cnt = 0
        for y in (*range(0, m_h, s), *range(height - m_h, height, s)):
            off = y * width
            for x in range(0, width, s):
                outer_sum += gray[off + x]
                outer_cnt += 1
        outer_mean = outer_sum / max(1, outer_cnt)

        # Center box (middle 50% width, middle 40% height)
        cx0, cx1 = width // 4, (3 * width) // 4
        cy0, cy1 = (3 * height) // 10, (7 * height) // 10
        c_sum = 0
        c_sq = 0
        c_cnt = 0
        for y in range(cy0, cy1, s):
            off = y * width
            for x in range(cx0, cx1, s):
                v = gray[off + x]
                c_sum += v
                c_sq += v * v
                c_cnt += 1
        c_mean = c_sum / max(1, c_cnt)
        c_std = math.sqrt(max(0.0, (c_sq / max(1, c_cnt)) - c_mean * c_mean))

        # Typical dimmed modal: outer < 110, center notably brighter (+50) with UI contrast.
        if outer_mean > 125 or c_mean - outer_mean < 45 or c_std < 12:
            return 0.0
        contrast_term = min(1.0, (c_mean - outer_mean - 40.0) / 100.0)
        scrim_term = min(1.0, max(0.0, (125.0 - outer_mean) / 70.0))
        return max(0.0, min(1.0, 0.55 * contrast_term + 0.45 * scrim_term))

    def _compute_keyboard_score(self, gray: bytes, width: int, height: int) -> float:
        """Estimate soft keyboard likelihood via horizontal edge density in bottom 34%."""
        if width < 20 or height < 30:
            return 0.0
        y_start = int(height * 0.66)
        step_x = max(1, self.sample_stride)
        step_y = max(2, self.sample_stride)
        edges = 0
        total = 0
        for y in range(y_start, height - 1, step_y):
            off = y * width
            for x in range(0, width - step_x, step_x):
                diff = gray[off + x + step_x] - gray[off + x]
                if diff >= 18 or diff <= -18:
                    edges += 1
                total += 1
        edge_ratio = edges / max(1, total)
        # Keyboards produce dense key-border grids (~18-45% strong transitions).
        if edge_ratio < 0.16:
            return 0.0
        return min(1.0, (edge_ratio - 0.12) / 0.25)
