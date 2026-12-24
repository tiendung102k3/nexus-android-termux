"""Low-latency FFmpeg streaming decoder tailored for Android Termux ARM64."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from dataclasses import dataclass

from nexus_engine.media.ring_buffer import LatestFrameBuffer, VideoFrame

_DECODER_PRIORITY: dict[str, tuple[str, ...]] = {
    "h264": ("h264_mediacodec", "h264"),
    "hevc": ("hevc_mediacodec", "hevc"),
    "av1": ("av1_mediacodec", "libdav1d", "av1"),
}


def _probe_decoder_usable(ffmpeg: str, decoder_name: str, codec: str) -> bool:
    """Verify MediaCodec actually initializes (CLI FFmpeg without JNI JVM falls back to SW NEON)."""
    if decoder_name.endswith("_mediacodec"):
        enc = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:r=30:d=0.05",
                "-frames:v", "1", "-c:v", "libx264", "-preset", "ultrafast",
                "-f", codec, "pipe:1",
            ],
            capture_output=True,
            timeout=5.0,
            check=False,
        )
        if enc.returncode != 0 or not enc.stdout:
            return False
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-c:v", decoder_name, "-f", codec, "-i", "pipe:0", "-f", "null", "-"],
            input=enc.stdout,
            capture_output=True,
            timeout=5.0,
            check=False,
        )
        err = proc.stderr.decode("utf-8", errors="ignore").lower()
        if proc.returncode != 0 or "no java virtual machine" in err or "assertion" in err or "failed" in err:
            return False
    return True


def select_ffmpeg_decoder(codec: str = "h264", prefer_hw: bool = True) -> str:
    """Select the fastest verified working decoder in Termux FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg executable not found on PATH (run `pkg install ffmpeg`)")
    candidates = _DECODER_PRIORITY.get(codec, (codec,))
    if not prefer_hw:
        return candidates[-1]
    proc = subprocess.run([ffmpeg, "-hide_banner", "-decoders"], capture_output=True, text=True, check=False)
    available = {line.split()[1] for line in proc.stdout.splitlines() if len(line.split()) >= 2}
    for cand in candidates:
        if cand in available and _probe_decoder_usable(ffmpeg, cand, codec):
            return cand
    return codec


@dataclass(frozen=True, slots=True)
class DecoderConfig:
    codec: str = "h264"
    out_width: int = 160
    out_height: int = 284
    pix_fmt: str = "gray"
    prefer_hw: bool = True
    threads: int = 2
    max_fps: float | None = None

    @property
    def frame_bytes(self) -> int:
        bpp = 1 if self.pix_fmt == "gray" else 3
        return self.out_width * self.out_height * bpp


class FFmpegStreamDecoder:
    """Streams raw elementary H.264/H.265/AV1 bytes into FFmpeg and emits decoded frames."""

    def __init__(self, config: DecoderConfig, ring_buffer: LatestFrameBuffer | None = None) -> None:
        self.config = config
        self.buffer = ring_buffer or LatestFrameBuffer(capacity=3)
        self.decoder_name = select_ffmpeg_decoder(config.codec, prefer_hw=config.prefer_hw)
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self.decoded_frames = 0
        self.started_at = 0.0
        self.last_error: str | None = None

    def build_command(self) -> list[str]:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise FileNotFoundError("ffmpeg executable not found on PATH")
        vf_parts: list[str] = []
        if self.config.max_fps is not None:
            vf_parts.append(f"fps={self.config.max_fps}")
        vf_parts.append(f"scale={self.config.out_width}:{self.config.out_height}:flags=fast_bilinear")
        return [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            str(self.config.threads),
            "-c:v",
            self.decoder_name,
            "-f",
            self.config.codec,
            "-i",
            "pipe:0",
            "-an",
            "-fps_mode",
            "passthrough",
            "-vf",
            ",".join(vf_parts),
            "-f",
            "rawvideo",
            "-pix_fmt",
            self.config.pix_fmt,
            "pipe:1",
        ]

    async def start(self) -> None:
        cmd = self.build_command()
        self.started_at = time.monotonic()
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._reader_task = asyncio.create_task(self._read_loop())

    async def feed(self, chunk: bytes) -> None:
        if not self._proc or not self._proc.stdin:
            raise RuntimeError("Decoder not started")
        self._proc.stdin.write(chunk)
        await self._proc.stdin.drain()

    async def finish_input(self) -> None:
        if self._proc and self._proc.stdin and not self._proc.stdin.is_closing():
            self._proc.stdin.close()
            await self._proc.stdin.wait_closed()
        if self._reader_task:
            await self._reader_task
        if self._proc:
            rc = await self._proc.wait()
            if rc != 0 and self._proc.stderr:
                err = (await self._proc.stderr.read()).decode("utf-8", errors="replace").strip()
                self.last_error = err or f"ffmpeg exited with {rc}"

    async def stop(self) -> None:
        if self._proc and self._proc.returncode is None:
            self._proc.kill()
            await self._proc.wait()
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass

    async def _read_loop(self) -> None:
        assert self._proc and self._proc.stdout
        size = self.config.frame_bytes
        while True:
            try:
                raw = await self._proc.stdout.readexactly(size)
            except asyncio.IncompleteReadError:
                break
            self.decoded_frames += 1
            self.buffer.push(
                width=self.config.out_width,
                height=self.config.out_height,
                pix_fmt=self.config.pix_fmt,
                data=raw,
                pts_us=int((time.monotonic() - self.started_at) * 1_000_000),
            )

    def latest_frame(self) -> VideoFrame | None:
        return self.buffer.latest()
