"""Visual State Engine (VSE) — converts Tier-0 (and future Tier 1-4) signals into typed UI states."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from nexus_engine.vision.tier0 import Tier0Metrics


class UiPhase(str, Enum):
    UNKNOWN = "UNKNOWN"
    IDLE_SETTLED = "IDLE_SETTLED"
    ANIMATING = "ANIMATING"
    SCROLLING = "SCROLLING"
    LOADING = "LOADING"
    TRANSITIONING = "TRANSITIONING"
    DIALOG_OVERLAY = "DIALOG_OVERLAY"
    KEYBOARD_OPEN = "KEYBOARD_OPEN"
    SECURE_BLANK = "SECURE_BLANK"


@dataclass(frozen=True, slots=True)
class UiElement:
    tid: int
    kind: str
    label: str
    box: tuple[int, int, int, int]
    conf: float
    src: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tid": self.tid,
            "kind": self.kind,
            "label": self.label,
            "box": list(self.box),
            "conf": round(self.conf, 3),
            "src": self.src,
        }


@dataclass(frozen=True, slots=True)
class StateSnapshot:
    device_id: str
    seq: int
    ts_monotonic: float
    phase: UiPhase
    settled: bool
    confidence: float
    fingerprint: str
    keyboard_open: bool
    scroll_end: bool
    global_mad: float
    changed_tile_ratio: float
    vertical_shift_px: int
    process_ms: float
    foreground_pkg: str | None = None
    active_anomaly: str | None = None
    key_elements: tuple[UiElement, ...] = field(default_factory=tuple)

    def to_compact_dict(self) -> dict[str, Any]:
        """Compact JSON emitted to AI / MCP — minimizes token overhead."""
        return {
            "device_id": self.device_id,
            "seq": self.seq,
            "phase": self.phase.value,
            "settled": self.settled,
            "confidence": round(self.confidence, 3),
            "fingerprint": self.fingerprint,
            "keyboard_open": self.keyboard_open,
            "scroll_end": self.scroll_end,
            "mad": self.global_mad,
            "changed_ratio": self.changed_tile_ratio,
            "vertical_shift_px": self.vertical_shift_px,
            "tier0_ms": self.process_ms,
            "foreground_pkg": self.foreground_pkg,
            "active_anomaly": self.active_anomaly,
            "key_elements": [e.to_dict() for e in self.key_elements],
        }


@dataclass(frozen=True, slots=True)
class StateTransition:
    seq: int
    ts_monotonic: float
    from_phase: UiPhase
    to_phase: UiPhase
    fingerprint: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "from": self.from_phase.value,
            "to": self.to_phase.value,
            "fingerprint": self.fingerprint,
            "reason": self.reason,
        }


class VisualStateEngine:
    """Maintains UI state graph, quiescence counter, scroll-end detector, and waiters."""

    def __init__(
        self,
        device_id: str,
        settle_frames: int = 3,
        settle_mad_threshold: float = 2.0,
        transition_ratio_threshold: float = 0.55,
        blank_streak_threshold: int = 3,
        history_size: int = 40,
    ) -> None:
        self.device_id = device_id
        self.settle_frames = settle_frames
        self.settle_mad_threshold = settle_mad_threshold
        self.transition_ratio_threshold = transition_ratio_threshold
        self.blank_streak_threshold = blank_streak_threshold

        self._stable_streak = 0
        self._blank_streak = 0
        self._small_anim_streak = 0
        self._no_scroll_streak = 0
        self._last_scroll_dhash: int | None = None
        self._scroll_end = False
        self._foreground_pkg: str | None = None
        self._elements: tuple[UiElement, ...] = ()

        self._current: StateSnapshot | None = None
        self._transitions: deque[StateTransition] = deque(maxlen=history_size)
        self._condition = asyncio.Condition()
        self._subscribers: list[Callable[[StateSnapshot, StateTransition | None], None]] = []

    @property
    def current(self) -> StateSnapshot | None:
        return self._current

    def recent_transitions(self, limit: int = 10) -> list[dict[str, Any]]:
        items = list(self._transitions)[-limit:]
        return [t.to_dict() for t in items]

    def set_foreground_pkg(self, pkg: str | None) -> None:
        self._foreground_pkg = pkg

    def set_elements(self, elements: list[UiElement]) -> None:
        self._elements = tuple(elements)

    def subscribe(self, cb: Callable[[StateSnapshot, StateTransition | None], None]) -> None:
        self._subscribers.append(cb)

    def register_scroll_attempt(self, before_dhash_hex: str, after_dhash_hex: str) -> bool:
        """Track consecutive scroll attempts yielding identical screen hash -> scroll_end."""
        if before_dhash_hex == after_dhash_hex:
            self._no_scroll_streak += 1
        else:
            self._no_scroll_streak = 0
        self._scroll_end = self._no_scroll_streak >= 2
        return self._scroll_end

    def ingest_tier0(self, m: Tier0Metrics) -> StateSnapshot:
        now = time.monotonic()

        # Blank / FLAG_SECURE streak tracking
        if m.is_blank_dark:
            self._blank_streak += 1
        else:
            self._blank_streak = 0

        # Stability / quiescence tracking
        is_quiet = m.global_mad <= self.settle_mad_threshold and m.changed_tile_ratio <= 0.04
        if is_quiet:
            self._stable_streak += 1
            self._small_anim_streak = 0
        else:
            self._stable_streak = 0
            if 0.01 < m.changed_tile_ratio <= 0.25 and abs(m.vertical_shift_px) < 4:
                self._small_anim_streak += 1
            else:
                self._small_anim_streak = 0

        settled = self._stable_streak >= self.settle_frames
        keyboard_open = m.keyboard_band_score >= 0.45
        anomaly: str | None = None

        # Phase classification
        if self._blank_streak >= self.blank_streak_threshold:
            phase = UiPhase.SECURE_BLANK
            conf = 0.9
            anomaly = "blank_or_flag_secure_frame"
            settled = False
        elif abs(m.vertical_shift_px) >= 4:
            phase = UiPhase.SCROLLING
            conf = 0.85
            self._scroll_end = False
            self._no_scroll_streak = 0
            self._last_scroll_dhash = m.dhash
        elif m.changed_tile_ratio >= self.transition_ratio_threshold and m.dhash_distance >= 8:
            phase = UiPhase.TRANSITIONING
            conf = 0.88
            settled = False
        elif m.dialog_scrim_score >= 0.45 and (settled or is_quiet):
            phase = UiPhase.DIALOG_OVERLAY
            conf = min(0.95, 0.55 + m.dialog_scrim_score * 0.4)
        elif keyboard_open and (settled or is_quiet):
            phase = UiPhase.KEYBOARD_OPEN
            conf = min(0.92, 0.55 + m.keyboard_band_score * 0.35)
        elif self._small_anim_streak >= 4:
            # Localized repeating motion (spinner/shimmer/video) while rest of UI is quiet.
            phase = UiPhase.LOADING
            conf = 0.72
            settled = False
        elif not is_quiet and m.changed_tile_ratio > 0.04:
            phase = UiPhase.ANIMATING
            conf = 0.75
            settled = False
        elif settled:
            phase = UiPhase.IDLE_SETTLED
            conf = 0.92
        else:
            phase = self._current.phase if self._current is not None else UiPhase.UNKNOWN
            conf = 0.55

        prev = self._current
        snap = StateSnapshot(
            device_id=self.device_id,
            seq=m.seq,
            ts_monotonic=now,
            phase=phase,
            settled=settled,
            confidence=conf,
            fingerprint=m.dhash_hex,
            keyboard_open=keyboard_open,
            scroll_end=self._scroll_end,
            global_mad=m.global_mad,
            changed_tile_ratio=m.changed_tile_ratio,
            vertical_shift_px=m.vertical_shift_px,
            process_ms=m.process_ms,
            foreground_pkg=self._foreground_pkg,
            active_anomaly=anomaly,
            key_elements=self._elements,
        )
        self._current = snap

        transition: StateTransition | None = None
        if prev is None or prev.phase != snap.phase:
            transition = StateTransition(
                seq=snap.seq,
                ts_monotonic=now,
                from_phase=prev.phase if prev else UiPhase.UNKNOWN,
                to_phase=snap.phase,
                fingerprint=snap.fingerprint,
                reason=(
                    f"mad={snap.global_mad},changed={snap.changed_tile_ratio},"
                    f"shift={snap.vertical_shift_px},dhash_d={m.dhash_distance}"
                ),
            )
            self._transitions.append(transition)

        for cb in self._subscribers:
            cb(snap, transition)

        return snap

    async def notify_waiters(self) -> None:
        async with self._condition:
            self._condition.notify_all()

    async def ingest_tier0_async(self, m: Tier0Metrics) -> StateSnapshot:
        snap = self.ingest_tier0(m)
        await self.notify_waiters()
        return snap

    async def wait_for(
        self,
        predicate: Callable[[StateSnapshot], bool],
        timeout: float = 5.0,
    ) -> StateSnapshot | None:
        """Adaptive wait: returns immediately once predicate holds on live state."""
        deadline = time.monotonic() + timeout
        async with self._condition:
            while True:
                if self._current is not None and predicate(self._current):
                    return self._current
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(self._condition.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return self._current if (self._current is not None and predicate(self._current)) else None
