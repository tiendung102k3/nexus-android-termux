"""Live scrcpy-server v5.1 launcher, video packet demuxer, and bidirectional control session.

Follows Genymobile/scrcpy v5.1 exact handshake (tunnel_forward=true):
1. Push pinned `scrcpy-server-v5.1` to `/data/local/tmp/nexus-scrcpy-server.jar`
2. Forward `tcp:<local_port>` -> `localabstract:scrcpy_<scid_hex>`
3. Start `app_process / com.genymobile.scrcpy.Server 5.1 scid=<hex> ...`
4. Connect video TCP socket -> read 1 dummy byte (`0x00`) -> 64-byte device name -> 4-byte VideoCodecId
5. Connect control TCP socket -> spawn `DeviceMessage` reader loop (`CLIPBOARD` / `ACK_CLIPBOARD`)
6. Loop reading 12-byte `SessionMeta` / `FrameMeta` + elementary stream packets -> FFmpeg decoder
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import random
import shutil
import socket
from collections.abc import Callable
from dataclasses import dataclass

from nexus_engine.media.decoder import DecoderConfig, FFmpegStreamDecoder
from nexus_engine.protocol.scrcpy_wire import (
    DEVICE_NAME_FIELD_LENGTH,
    SCRCPY_SERVER_VERSION,
    DeviceMessage,
    DeviceMessageType,
    FrameMeta,
    SessionMeta,
    VideoCodecId,
    parse_device_message,
    parse_device_name,
    parse_stream_meta_12,
    parse_video_codec_header,
)
from nexus_engine.transport.adb_client import AdbClient

REMOTE_JAR_PATH = "/data/local/tmp/nexus-scrcpy-server.jar"
PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
MANIFEST_PATH = PROJECT_ROOT / "assets" / "scrcpy" / "manifest.json"


def _pick_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def get_local_scrcpy_jar() -> pathlib.Path:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    jar = MANIFEST_PATH.parent / manifest["asset_name"]
    if not jar.exists():
        raise FileNotFoundError(
            f"Pinned scrcpy-server binary not found at {jar}. Run `python3 scripts/download_scrcpy_server.py`."
        )
    return jar


@dataclass
class ScrcpyOptions:
    max_size: int = 720
    max_fps: int = 30
    video_bit_rate: int = 4_000_000
    video_codec: str = "h264"
    tunnel_forward: bool = True
    audio: bool = False
    control: bool = True
    send_dummy_byte: bool = True
    send_device_meta: bool = True
    send_codec_meta: bool = True
    send_frame_meta: bool = True
    cleanup: bool = True
    stay_awake: bool = False
    new_display: str | None = None
    vd_name: str | None = None
    decoder_out_width: int = 160
    decoder_out_height: int = 284
    decoder_pix_fmt: str = "gray"

    def build_server_args(self, scid_hex: str) -> list[str]:
        args = [
            f"scid={scid_hex}",
            "log_level=warn",
            f"video_codec={self.video_codec}",
            f"max_size={self.max_size}",
            f"max_fps={self.max_fps}",
            f"video_bit_rate={self.video_bit_rate}",
            f"tunnel_forward={'true' if self.tunnel_forward else 'false'}",
            f"audio={'true' if self.audio else 'false'}",
            f"control={'true' if self.control else 'false'}",
            f"send_dummy_byte={'true' if self.send_dummy_byte else 'false'}",
            f"send_device_meta={'true' if self.send_device_meta else 'false'}",
            f"send_codec_meta={'true' if self.send_codec_meta else 'false'}",
            f"send_frame_meta={'true' if self.send_frame_meta else 'false'}",
            f"cleanup={'true' if self.cleanup else 'false'}",
            f"stay_awake={'true' if self.stay_awake else 'false'}",
        ]
        if self.new_display:
            args.append(f"new_display={self.new_display}")
        if self.vd_name:
            args.append(f"vd_name={self.vd_name}")
        return args


class ScrcpyStreamSession:
    """Manages an active scrcpy v5.1 video + control stream (works with real ADB or TCP loopback mock)."""

    def __init__(
        self,
        serial: str,
        options: ScrcpyOptions | None = None,
        adb: AdbClient | None = None,
        on_clipboard: Callable[[str], None] | None = None,
        on_session_meta: Callable[[SessionMeta], None] | None = None,
    ) -> None:
        self.serial = serial
        self.options = options or ScrcpyOptions()
        self.adb = adb or AdbClient()
        self.on_clipboard = on_clipboard
        self.on_session_meta = on_session_meta

        self.scid = random.randint(1, 0x7FFFFFFF)
        self.scid_hex = f"{self.scid:08x}"
        self.local_port: int | None = None
        self.device_name: str = ""
        self.codec_id: VideoCodecId | None = None
        self.current_width: int = 0
        self.current_height: int = 0
        self.last_clipboard: str | None = None
        self.last_ack_sequence: int | None = None
        self.packets_received: int = 0
        self.bytes_received: int = 0
        self.keyframes_received: int = 0
        self.config_packets_received: int = 0

        self.decoder: FFmpegStreamDecoder | None = None
        self._video_reader: asyncio.StreamReader | None = None
        self._video_writer: asyncio.StreamWriter | None = None
        self._ctrl_reader: asyncio.StreamReader | None = None
        self._ctrl_writer: asyncio.StreamWriter | None = None
        self._server_proc: asyncio.subprocess.Process | None = None
        self._video_task: asyncio.Task[None] | None = None
        self._ctrl_task: asyncio.Task[None] | None = None
        self._forwarded = False

    @property
    def control_writer(self) -> asyncio.StreamWriter | None:
        return self._ctrl_writer

    async def start_over_adb(self) -> None:
        """Push scrcpy-server-v5.1, launch via app_process over ADB, and connect sockets."""
        adb_bin = shutil.which("adb")
        if not adb_bin:
            raise FileNotFoundError("`adb` binary not found on PATH.")
        jar = get_local_scrcpy_jar()
        await self.adb.push(self.serial, str(jar), REMOTE_JAR_PATH)

        port = _pick_free_tcp_port()
        self.local_port = port
        await self.adb.forward(self.serial, f"tcp:{port}", f"localabstract:scrcpy_{self.scid_hex}")
        self._forwarded = True

        server_args = self.options.build_server_args(self.scid_hex)
        shell_cmd = (
            f"CLASSPATH={REMOTE_JAR_PATH} app_process / "
            f"com.genymobile.scrcpy.Server {SCRCPY_SERVER_VERSION} "
            + " ".join(server_args)
        )
        self._server_proc = await asyncio.create_subprocess_exec(
            adb_bin,
            "-s",
            self.serial,
            "shell",
            shell_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Wait for LocalServerSocket to bind on target (adb forward accepts TCP before app_process binds,
        # which causes an immediate EOF / IncompleteReadError on the first few attempts).
        last_err: Exception | None = None
        for _ in range(40):
            if self._server_proc.returncode is not None:
                out_b, err_b = await self._server_proc.communicate()
                msg = (out_b + err_b).decode("utf-8", errors="replace").strip()
                await self.close()
                raise RuntimeError(f"scrcpy-server exited ({self._server_proc.returncode}): {msg}")
            try:
                await self.connect_tcp("127.0.0.1", port)
                return
            except (OSError, asyncio.IncompleteReadError, EOFError, asyncio.TimeoutError) as exc:
                last_err = exc
                await self._close_sockets()
                await asyncio.sleep(0.1)
        await self.close()
        raise RuntimeError(f"Failed to connect to scrcpy-server on tcp:{port}: {last_err}")

    async def _close_sockets(self) -> None:
        for w in (self._video_writer, self._ctrl_writer):
            if w is not None:
                w.close()
                try:
                    await w.wait_closed()
                except OSError:
                    pass
        self._video_reader = None
        self._video_writer = None
        self._ctrl_reader = None
        self._ctrl_writer = None

    async def connect_tcp(self, host: str, port: int, start_decoder: bool = True) -> None:
        """Connect video + optional control sockets directly (usable for live ADB forward or tests)."""
        try:
            self._video_reader, self._video_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=3.0
            )
            if self.options.send_dummy_byte:
                dummy = await asyncio.wait_for(self._video_reader.readexactly(1), timeout=3.0)
                if dummy != b"\x00":
                    raise RuntimeError(f"Unexpected scrcpy dummy byte: {dummy!r}")

            if self.options.control:
                self._ctrl_reader, self._ctrl_writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=3.0
                )

            if self.options.send_device_meta:
                raw_name = await asyncio.wait_for(
                    self._video_reader.readexactly(DEVICE_NAME_FIELD_LENGTH), timeout=5.0
                )
                self.device_name = parse_device_name(raw_name)

            if self.options.send_codec_meta:
                codec_hdr = await asyncio.wait_for(self._video_reader.readexactly(4), timeout=5.0)
                self.codec_id = parse_video_codec_header(codec_hdr)
                if self.codec_id is None:
                    raise RuntimeError("scrcpy-server disabled video stream (code=0)")
        except Exception:
            await self._close_sockets()
            raise

        if start_decoder:
            codec_name = self.codec_id.ffmpeg_name if self.codec_id else self.options.video_codec
            cfg = DecoderConfig(
                codec=codec_name,
                out_width=self.options.decoder_out_width,
                out_height=self.options.decoder_out_height,
                pix_fmt=self.options.decoder_pix_fmt,
                prefer_hw=True,
                threads=2,
            )
            self.decoder = FFmpegStreamDecoder(cfg)
            await self.decoder.start()

        self._video_task = asyncio.create_task(self._video_demux_loop())
        if self._ctrl_reader is not None:
            self._ctrl_task = asyncio.create_task(self._control_read_loop())

    async def _video_demux_loop(self) -> None:
        assert self._video_reader is not None
        try:
            while True:
                if self.options.send_frame_meta:
                    meta_raw = await self._video_reader.readexactly(12)
                    meta = parse_stream_meta_12(meta_raw)
                    if isinstance(meta, SessionMeta):
                        self.current_width = meta.width
                        self.current_height = meta.height
                        if self.on_session_meta:
                            self.on_session_meta(meta)
                        continue
                    assert isinstance(meta, FrameMeta)
                    payload = await self._video_reader.readexactly(meta.packet_size)
                    if meta.is_config:
                        self.config_packets_received += 1
                    elif meta.is_keyframe:
                        self.keyframes_received += 1
                else:
                    payload = await self._video_reader.read(65536)
                    if not payload:
                        break
                self.packets_received += 1
                self.bytes_received += len(payload)
                if self.decoder is not None:
                    await self.decoder.feed(payload)
        except (asyncio.IncompleteReadError, ConnectionError, BrokenPipeError):
            pass
        finally:
            if self.decoder is not None:
                await self.decoder.finish_input()

    async def _control_read_loop(self) -> None:
        assert self._ctrl_reader is not None
        try:
            while True:
                msg: DeviceMessage = await parse_device_message(self._ctrl_reader)
                if msg.type == DeviceMessageType.CLIPBOARD and msg.text is not None:
                    self.last_clipboard = msg.text
                    if self.on_clipboard:
                        self.on_clipboard(msg.text)
                elif msg.type == DeviceMessageType.ACK_CLIPBOARD and msg.sequence is not None:
                    self.last_ack_sequence = msg.sequence
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    async def wait_video_done(self, timeout: float = 5.0) -> None:
        if self._video_task is not None:
            await asyncio.wait_for(self._video_task, timeout=timeout)

    async def close(self) -> None:
        for task in (self._video_task, self._ctrl_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self.decoder is not None:
            await self.decoder.stop()
        for w in (self._video_writer, self._ctrl_writer):
            if w is not None:
                w.close()
                try:
                    await w.wait_closed()
                except OSError:
                    pass
        if self._server_proc and self._server_proc.returncode is None:
            self._server_proc.kill()
            await self._server_proc.wait()
        if self._forwarded and self.local_port is not None:
            try:
                await self.adb.kill_forward(self.serial, f"tcp:{self.local_port}")
            except Exception:
                pass
            self._forwarded = False
