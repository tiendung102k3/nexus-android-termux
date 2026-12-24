"""Per-device isolated session combining ring buffer, VSE, ByteTrack, OCR, U2, Executor, and scrcpy control."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from typing import Any

from nexus_engine.executor.engine import ContinuousExecutor
from nexus_engine.executor.policy import SafetyPolicy
from nexus_engine.executor.trajectories import build_swipe_trajectory
from nexus_engine.media.ring_buffer import LatestFrameBuffer
from nexus_engine.protocol.scrcpy_wire import (
    AKEY_EVENT_ACTION_DOWN,
    AKEY_EVENT_ACTION_UP,
    AMOTION_EVENT_ACTION_DOWN,
    AMOTION_EVENT_ACTION_MOVE,
    AMOTION_EVENT_ACTION_UP,
    encode_back_or_screen_on,
    encode_inject_keycode,
    encode_inject_touch_event,
    encode_start_app,
    encode_text_smart,
)
from nexus_engine.state.vse import VisualStateEngine
from nexus_engine.transport.scrcpy_session import ScrcpyOptions, ScrcpyStreamSession
from nexus_engine.u2_bridge.client import LazyU2Bridge
from nexus_engine.vision.detector import PluggableUiDetector
from nexus_engine.vision.fusion import fuse_elements
from nexus_engine.vision.ocr import RoiOcrEngine
from nexus_engine.vision.tier0 import Tier0Analyzer
from nexus_engine.vision.tier1 import CyclicMotionDetector, encode_jpeg_snapshot
from nexus_engine.vision.tracker import ByteTracker


@dataclass
class StreamProfile:
    max_size: int = 720
    max_fps: int = 30
    bitrate: int = 4_000_000
    codec: str = "h264"

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_size": self.max_size,
            "max_fps": self.max_fps,
            "bitrate": self.bitrate,
            "codec": self.codec,
        }


class DeviceSession:
    """Isolated runtime state for a single Android target."""

    def __init__(
        self,
        device_id: str,
        screen_width: int = 1080,
        screen_height: int = 2400,
        profile: StreamProfile | None = None,
        policy: SafetyPolicy | None = None,
    ) -> None:
        self.device_id = device_id
        self.screen_width = screen_width
        self.screen_height = screen_height
        self.profile = profile or StreamProfile()
        self.policy = policy or SafetyPolicy()

        self.ring_buffer = LatestFrameBuffer(capacity=3)
        self.tier0 = Tier0Analyzer()
        self.cyclic_motion = CyclicMotionDetector()
        self.detector = PluggableUiDetector(backend="auto")
        self.tracker = ByteTracker()
        self.ocr = RoiOcrEngine(backend="auto")
        self.u2_bridge = LazyU2Bridge(serial=device_id)
        self.vse = VisualStateEngine(device_id=device_id)
        self.executor = ContinuousExecutor(device_id=device_id, vse=self.vse, adapter=self, policy=self.policy)

        self._control_writer: asyncio.StreamWriter | None = None
        self._scrcpy_session: ScrcpyStreamSession | None = None
        self._ingest_task: asyncio.Task[None] | None = None
        self._clip_seq = 0
        self.control_packets_sent = 0
        self.last_text_route: str | None = None
        self.connected = False
        self.tier0_runs = 0
        self.tier2_runs = 0
        self.tier3_runs = 0

    def attach_control_writer(self, writer: asyncio.StreamWriter) -> None:
        self._control_writer = writer
        self.connected = True

    def detach_control_writer(self) -> None:
        self._control_writer = None
        self.connected = False

    async def start_stream(self, decoder_w: int = 160, decoder_h: int = 284) -> dict[str, Any]:
        """Start live scrcpy v5.1 stream over ADB and feed frames continuously into VSE."""
        if self._scrcpy_session is not None and self.connected:
            return {"ok": True, "already_running": True, "screen": f"{self.screen_width}x{self.screen_height}"}

        def _on_meta(meta: Any) -> None:
            if meta.width > 0 and meta.height > 0:
                self.screen_width = meta.width
                self.screen_height = meta.height

        opts = ScrcpyOptions(
            max_size=self.profile.max_size,
            max_fps=self.profile.max_fps,
            video_bit_rate=self.profile.bitrate,
            video_codec=self.profile.codec,
            decoder_out_width=decoder_w,
            decoder_out_height=decoder_h,
            decoder_pix_fmt="gray",
            control=True,
        )
        sess = ScrcpyStreamSession(serial=self.device_id, options=opts, on_session_meta=_on_meta)
        await sess.start_over_adb()
        self._scrcpy_session = sess
        if sess.control_writer is not None:
            self.attach_control_writer(sess.control_writer)
        if sess.current_width > 0 and sess.current_height > 0:
            self.screen_width = sess.current_width
            self.screen_height = sess.current_height
        self._ingest_task = asyncio.create_task(self._live_ingest_loop(sess))
        return {
            "ok": True,
            "device_id": self.device_id,
            "device_name": sess.device_name,
            "codec": sess.codec_id.ffmpeg_name if sess.codec_id else self.profile.codec,
            "screen": f"{self.screen_width}x{self.screen_height}",
        }

    async def stop_stream(self) -> dict[str, Any]:
        if self._ingest_task and not self._ingest_task.done():
            self._ingest_task.cancel()
            try:
                await self._ingest_task
            except asyncio.CancelledError:
                pass
        self._ingest_task = None
        if self._scrcpy_session is not None:
            await self._scrcpy_session.close()
            self._scrcpy_session = None
        self.detach_control_writer()
        return {"ok": True, "device_id": self.device_id, "stopped": True}

    async def _live_ingest_loop(self, sess: ScrcpyStreamSession) -> None:
        last_seq = 0
        try:
            while self._scrcpy_session is sess:
                if sess.decoder is not None:
                    fr = sess.decoder.latest_frame()
                    if fr is not None and fr.seq != last_seq:
                        last_seq = fr.seq
                        await self.ingest_raw_frame(fr.width, fr.height, fr.pix_fmt, fr.data)
                await asyncio.sleep(0.015)
        except asyncio.CancelledError:
            pass

    async def _send_control(self, payload: bytes) -> None:
        if self._control_writer is None:
            raise RuntimeError(f"Control socket not connected for device {self.device_id}")
        self._control_writer.write(payload)
        await self._control_writer.drain()
        self.control_packets_sent += 1

    async def tap(self, x: int, y: int) -> None:
        down = encode_inject_touch_event(AMOTION_EVENT_ACTION_DOWN, x, y, self.screen_width, self.screen_height, pressure=1.0)
        up = encode_inject_touch_event(AMOTION_EVENT_ACTION_UP, x, y, self.screen_width, self.screen_height, pressure=0.0)
        await self._send_control(down)
        await asyncio.sleep(0.025)
        await self._send_control(up)

    async def swipe(self, x0: int, y0: int, x1: int, y1: int, duration_ms: int = 260) -> None:
        pts = build_swipe_trajectory(x0, y0, x1, y1, duration_ms=duration_ms, steps=12)
        for i, pt in enumerate(pts):
            if pt.delay_ms > 0:
                await asyncio.sleep(pt.delay_ms / 1000.0)
            if i == 0:
                action = AMOTION_EVENT_ACTION_DOWN
            elif i == len(pts) - 1:
                action = AMOTION_EVENT_ACTION_UP
            else:
                action = AMOTION_EVENT_ACTION_MOVE
            pkt = encode_inject_touch_event(action, pt.x, pt.y, self.screen_width, self.screen_height, pressure=pt.pressure)
            await self._send_control(pkt)

    async def type_text(self, text: str) -> str:
        self._clip_seq += 1
        route, pkt = encode_text_smart(text, sequence=self._clip_seq)
        self.last_text_route = route
        await self._send_control(pkt)
        return route

    async def press_key(self, keycode: int) -> None:
        await self._send_control(encode_inject_keycode(AKEY_EVENT_ACTION_DOWN, keycode))
        await self._send_control(encode_inject_keycode(AKEY_EVENT_ACTION_UP, keycode))

    async def launch_app(self, package: str) -> None:
        await self._send_control(encode_start_app(package))
        self.vse.set_foreground_pkg(package)

    async def back(self) -> None:
        await self._send_control(encode_back_or_screen_on(AKEY_EVENT_ACTION_DOWN))
        await self._send_control(encode_back_or_screen_on(AKEY_EVENT_ACTION_UP))

    async def ingest_raw_frame(
        self,
        width: int,
        height: int,
        pix_fmt: str,
        data: bytes,
        force_detect: bool = False,
    ) -> dict[str, Any]:
        self.ring_buffer.push(width, height, pix_fmt, data)
        m = self.tier0.analyze(data, width, height, pix_fmt)
        self.tier0_runs += 1
        self.cyclic_motion.update(m.dirty_rois, m.changed_tile_ratio)

        # Event-driven Tier-2 + ByteTrack: ONLY when forced or significant screen change
        if force_detect or m.dhash_distance >= 10:
            det_res = self.detector.detect(data, width, height, pix_fmt=pix_fmt)
            self.tier2_runs += 1
            tracks = self.tracker.update(det_res.detections)
            sx = self.screen_width / max(1, width)
            sy = self.screen_height / max(1, height)
            fused = fuse_elements(tracks, scale_x=sx, scale_y=sy)
            self.vse.set_elements(fused)

        snap = await self.vse.ingest_tier0_async(m)
        return snap.to_compact_dict()

    def observe_elements(self, run_detect_if_empty: bool = True) -> dict[str, Any]:
        frame = self.ring_buffer.latest()
        if run_detect_if_empty and not (self.vse.current and self.vse.current.key_elements) and frame is not None:
            det_res = self.detector.detect(frame.data, frame.width, frame.height, pix_fmt=frame.pix_fmt)
            self.tier2_runs += 1
            tracks = self.tracker.update(det_res.detections)
            sx = self.screen_width / max(1, frame.width)
            sy = self.screen_height / max(1, frame.height)
            self.vse.set_elements(fuse_elements(tracks, scale_x=sx, scale_y=sy))
        elements = list(self.vse.current.key_elements) if self.vse.current else []
        return {
            "device_id": self.device_id,
            "detector_backend": self.detector.backend,
            "count": len(elements),
            "elements": [e.to_dict() for e in elements],
        }

    def ocr_region(self, roi: tuple[int, int, int, int] | None = None) -> dict[str, Any]:
        frame = self.ring_buffer.latest()
        if frame is None:
            return {"available": False, "text": "", "lines": [], "error": "No frame buffered yet"}
        self.tier3_runs += 1
        return self.ocr.read_region(frame.data, frame.width, frame.height, pix_fmt=frame.pix_fmt, roi=roi).to_dict()

    def snapshot_jpeg(self, crop: tuple[int, int, int, int] | None = None, quality: int = 6) -> dict[str, Any]:
        frame = self.ring_buffer.latest()
        if frame is None:
            return {"available": False, "error": "No frame buffered yet"}
        jpg = encode_jpeg_snapshot(frame.data, frame.width, frame.height, pix_fmt=frame.pix_fmt, crop=crop, quality=quality)
        return {
            "available": True,
            "mime_type": "image/jpeg",
            "frame_seq": frame.seq,
            "width": frame.width,
            "height": frame.height,
            "bytes": len(jpg),
            "base64": base64.b64encode(jpg).decode("ascii"),
        }

    def query_ui_tree(self, text_filter: str | None = None, resource_id_filter: str | None = None) -> dict[str, Any]:
        return self.u2_bridge.query_tree(text_filter=text_filter, resource_id_filter=resource_id_filter)

    def health(self) -> dict[str, Any]:
        snap = self.vse.current
        return {
            "device_id": self.device_id,
            "connected": self.connected,
            "screen": f"{self.screen_width}x{self.screen_height}",
            "profile": self.profile.to_dict(),
            "ring_buffer": self.ring_buffer.stats(),
            "control_packets_sent": self.control_packets_sent,
            "tier_runs": {"tier0": self.tier0_runs, "tier2": self.tier2_runs, "tier3": self.tier3_runs},
            "phase": snap.phase.value if snap else "UNKNOWN",
            "active_tasks": len([t for t in self.executor.list_tasks() if t["status"] in ("running", "paused", "waiting_ai")]),
        }
