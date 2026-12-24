"""Drop-oldest ring buffer ensuring low-latency latest-frame processing."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class VideoFrame:
    seq: int
    width: int
    height: int
    pix_fmt: str
    data: bytes
    pts_us: int
    captured_monotonic_ns: int = field(default_factory=time.monotonic_ns)

    @property
    def byte_size(self) -> int:
        return len(self.data)


class LatestFrameBuffer:
    """Thread-safe bounded drop-oldest buffer tracking drop count & throughput."""

    def __init__(self, capacity: int = 3) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self._buf: deque[VideoFrame] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._seq = 0
        self.pushed_total = 0
        self.dropped_total = 0

    def push(self, width: int, height: int, pix_fmt: str, data: bytes, pts_us: int = 0) -> VideoFrame:
        with self._lock:
            self._seq += 1
            if len(self._buf) == self.capacity:
                self.dropped_total += 1
            frame = VideoFrame(
                seq=self._seq,
                width=width,
                height=height,
                pix_fmt=pix_fmt,
                data=data,
                pts_us=pts_us,
            )
            self._buf.append(frame)
            self.pushed_total += 1
            return frame

    def latest(self) -> VideoFrame | None:
        with self._lock:
            return self._buf[-1] if self._buf else None

    def pop_latest(self) -> VideoFrame | None:
        """Consume latest frame and drop any older stale frames queued behind it."""
        with self._lock:
            if not self._buf:
                return None
            frame = self._buf[-1]
            stale = len(self._buf) - 1
            self._buf.clear()
            if stale > 0:
                self.dropped_total += stale
            return frame

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "capacity": self.capacity,
                "buffered": len(self._buf),
                "pushed_total": self.pushed_total,
                "dropped_total": self.dropped_total,
                "last_seq": self._seq,
            }
