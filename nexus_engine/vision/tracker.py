"""Pure-Python MIT ByteTrack-inspired Multi-Object Tracker (zero external dependencies).

Implements:
- Constant-velocity smoothing / prediction per track [cx, cy, w, h, vx, vy]
- Two-stage association (high-confidence detections first, then low-confidence recovery)
- Greedy optimal IoU matching (fast on ARM64 CPUs with zero SciPy/NumPy overhead)
- Track lifecycle: TRACKED -> LOST -> REMOVED after max_lost frames
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Detection:
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float
    kind: str = "ui_element"
    label: str = ""

    @property
    def w(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def h(self) -> float:
        return max(0.0, self.y1 - self.y0)


@dataclass
class Track:
    track_id: int
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float
    kind: str
    label: str = ""
    vx: float = 0.0
    vy: float = 0.0
    age: int = 1
    hits: int = 1
    lost_frames: int = 0
    state: str = "tracked"  # tracked | lost | removed

    @property
    def box_int(self) -> tuple[int, int, int, int]:
        return (round(self.x0), round(self.y0), round(self.x1), round(self.y1))

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) * 0.5, (self.y0 + self.y1) * 0.5)

    def predict(self) -> None:
        self.x0 += self.vx
        self.x1 += self.vx
        self.y0 += self.vy
        self.y1 += self.vy
        # Mild velocity damping keeps UI boxes stable after scrolling stops.
        self.vx *= 0.6
        self.vy *= 0.6
        self.age += 1

    def update(self, det: Detection, alpha: float = 0.65) -> None:
        ocx, ocy = self.center
        ncx = (det.x0 + det.x1) * 0.5
        ncy = (det.y0 + det.y1) * 0.5
        self.vx = alpha * (ncx - ocx) + (1.0 - alpha) * self.vx
        self.vy = alpha * (ncy - ocy) + (1.0 - alpha) * self.vy
        self.x0 = det.x0
        self.y0 = det.y0
        self.x1 = det.x1
        self.y1 = det.y1
        self.conf = det.conf
        self.kind = det.kind
        if det.label:
            self.label = det.label
        self.hits += 1
        self.lost_frames = 0
        self.state = "tracked"


def bbox_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def _match_iou(
    tracks: list[Track],
    dets: list[Detection],
    min_iou: float,
) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    if not tracks or not dets:
        return [], list(range(len(tracks))), list(range(len(dets)))

    pairs: list[tuple[float, int, int]] = []
    for ti, t in enumerate(tracks):
        tbox = (t.x0, t.y0, t.x1, t.y1)
        for di, d in enumerate(dets):
            iou = bbox_iou(tbox, (d.x0, d.y0, d.x1, d.y1))
            if iou >= min_iou:
                pairs.append((iou, ti, di))
    pairs.sort(key=lambda item: item[0], reverse=True)

    used_t: set[int] = set()
    used_d: set[int] = set()
    matches: list[tuple[int, int]] = []
    for _, ti, di in pairs:
        if ti not in used_t and di not in used_d:
            used_t.add(ti)
            used_d.add(di)
            matches.append((ti, di))

    unmatched_t = [i for i in range(len(tracks)) if i not in used_t]
    unmatched_d = [i for i in range(len(dets)) if i not in used_d]
    return matches, unmatched_t, unmatched_d


@dataclass
class ByteTracker:
    high_thresh: float = 0.50
    low_thresh: float = 0.15
    match_iou_high: float = 0.30
    match_iou_low: float = 0.20
    max_lost: int = 12
    _next_id: int = 1
    _tracks: list[Track] = field(default_factory=list)

    def reset(self) -> None:
        self._tracks.clear()
        self._next_id = 1

    def active_tracks(self) -> list[Track]:
        return [t for t in self._tracks if t.state == "tracked"]

    def update(self, detections: list[Detection]) -> list[Track]:
        # 1. Predict motion for existing tracks
        for t in self._tracks:
            t.predict()

        # 2. Partition detections (ByteTrack core insight: keep low-conf boxes for recovery)
        high_dets = [d for d in detections if d.conf >= self.high_thresh]
        low_dets = [d for d in detections if self.low_thresh <= d.conf < self.high_thresh]

        # 3. Stage 1: match active/lost tracks with high-confidence detections
        matches1, unmatched_t_idx, unmatched_hd_idx = _match_iou(self._tracks, high_dets, self.match_iou_high)
        for ti, di in matches1:
            self._tracks[ti].update(high_dets[di])

        # 4. Stage 2: match remaining tracks with low-confidence detections
        rem_tracks = [self._tracks[i] for i in unmatched_t_idx]
        matches2, still_unmatched_rel, _ = _match_iou(rem_tracks, low_dets, self.match_iou_low)
        for rel_ti, di in matches2:
            rem_tracks[rel_ti].update(low_dets[di])

        # 5. Age unmatched tracks & prune expired ones
        for rel_ti in still_unmatched_rel:
            t = rem_tracks[rel_ti]
            t.lost_frames += 1
            t.state = "removed" if t.lost_frames > self.max_lost else "lost"
        self._tracks = [t for t in self._tracks if t.state != "removed"]

        # 6. Spawn new tracks for unmatched high-confidence detections
        for di in unmatched_hd_idx:
            d = high_dets[di]
            self._tracks.append(
                Track(
                    track_id=self._next_id,
                    x0=d.x0,
                    y0=d.y0,
                    x1=d.x1,
                    y1=d.y1,
                    conf=d.conf,
                    kind=d.kind,
                    label=d.label,
                )
            )
            self._next_id += 1

        return self.active_tracks()
