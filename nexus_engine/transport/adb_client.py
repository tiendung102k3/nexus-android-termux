"""Pure-Python async ADB server protocol client (`127.0.0.1:5037`) with CLI helpers.

Works with zero external Python dependencies across Windows, macOS, Linux, and Termux ARM64.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass


class AdbError(RuntimeError):
    """Raised when ADB server returns FAIL or encounters a protocol error."""


@dataclass(frozen=True, slots=True)
class AdbDeviceInfo:
    serial: str
    state: str
    product: str | None = None
    model: str | None = None
    device: str | None = None
    transport_id: str | None = None

    @property
    def is_online(self) -> bool:
        return self.state == "device"

    @property
    def connection_type(self) -> str:
        if ":" in self.serial or self.serial.startswith("adb-"):
            return "wireless"
        return "usb"


def parse_devices_long(text: str) -> list[AdbDeviceInfo]:
    devices: list[AdbDeviceInfo] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        kv: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                kv[k] = v
        devices.append(
            AdbDeviceInfo(
                serial=serial,
                state=state,
                product=kv.get("product"),
                model=kv.get("model"),
                device=kv.get("device"),
                transport_id=kv.get("transport_id"),
            )
        )
    return devices


class AdbClient:
    """Async client speaking ADB smartsocket wire protocol directly over TCP."""

    def __init__(self, host: str = "127.0.0.1", port: int = 5037, timeout: float = 10.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(asyncio.open_connection(self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise AdbError(f"Cannot connect to ADB server at {self.host}:{self.port}: {exc}") from exc

    async def _send_cmd(self, writer: asyncio.StreamWriter, cmd: str) -> None:
        payload = cmd.encode("utf-8")
        frame = f"{len(payload):04x}".encode("ascii") + payload
        writer.write(frame)
        await writer.drain()

    async def _read_status(self, reader: asyncio.StreamReader) -> None:
        status = await asyncio.wait_for(reader.readexactly(4), timeout=self.timeout)
        if status == b"OKAY":
            return
        if status == b"FAIL":
            len_hex = await asyncio.wait_for(reader.readexactly(4), timeout=self.timeout)
            msg_len = int(len_hex.decode("ascii"), 16)
            msg = (await asyncio.wait_for(reader.readexactly(msg_len), timeout=self.timeout)).decode("utf-8", errors="replace")
            raise AdbError(f"ADB command failed: {msg}")
        raise AdbError(f"Unexpected ADB status: {status!r}")

    async def _read_length_prefixed(self, reader: asyncio.StreamReader) -> str:
        len_hex = await asyncio.wait_for(reader.readexactly(4), timeout=self.timeout)
        msg_len = int(len_hex.decode("ascii"), 16)
        data = await asyncio.wait_for(reader.readexactly(msg_len), timeout=self.timeout)
        return data.decode("utf-8", errors="replace")

    async def host_query(self, cmd: str) -> str:
        reader, writer = await self._connect()
        try:
            await self._send_cmd(writer, cmd)
            await self._read_status(reader)
            return await self._read_length_prefixed(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    async def server_version(self) -> int:
        hex_ver = await self.host_query("host:version")
        return int(hex_ver.strip(), 16)

    async def list_devices(self) -> list[AdbDeviceInfo]:
        raw = await self.host_query("host:devices-l")
        return parse_devices_long(raw)

    async def track_devices(self) -> AsyncIterator[list[AdbDeviceInfo]]:
        """Stream push updates whenever devices attach, detach, or change state."""
        reader, writer = await self._connect()
        try:
            await self._send_cmd(writer, "host:track-devices")
            await self._read_status(reader)
            while True:
                len_hex = await reader.readexactly(4)
                msg_len = int(len_hex.decode("ascii"), 16)
                payload = await reader.readexactly(msg_len) if msg_len > 0 else b""
                yield parse_devices_long(payload.decode("utf-8", errors="replace"))
        finally:
            writer.close()
            await writer.wait_closed()

    async def shell(self, serial: str, command: str) -> str:
        reader, writer = await self._connect()
        try:
            await self._send_cmd(writer, f"host:transport:{serial}")
            await self._read_status(reader)
            await self._send_cmd(writer, f"shell:{command}")
            await self._read_status(reader)
            data = await asyncio.wait_for(reader.read(), timeout=self.timeout)
            return data.decode("utf-8", errors="replace")
        finally:
            writer.close()
            await writer.wait_closed()

    async def forward(self, serial: str, local: str, remote: str, norebind: bool = True) -> None:
        prefix = f"host-serial:{serial}:forward:"
        cmd = f"{prefix}norebind:{local};{remote}" if norebind else f"{prefix}{local};{remote}"
        reader, writer = await self._connect()
        try:
            await self._send_cmd(writer, cmd)
            await self._read_status(reader)
            await self._read_status(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    async def kill_forward(self, serial: str, local: str) -> None:
        reader, writer = await self._connect()
        try:
            await self._send_cmd(writer, f"host-serial:{serial}:killforward:{local}")
            await self._read_status(reader)
        finally:
            writer.close()
            await writer.wait_closed()

    async def _run_adb_cli(self, *args: str) -> tuple[int, str]:
        adb_bin = shutil.which("adb")
        if not adb_bin:
            raise AdbError("`adb` binary not found on PATH (install android-tools).")
        proc = await asyncio.create_subprocess_exec(
            adb_bin,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        return proc.returncode or 0, stdout.decode("utf-8", errors="replace").strip()

    async def connect_wireless(self, host_port: str) -> str:
        rc, out = await self._run_adb_cli("connect", host_port)
        if rc != 0 or "failed" in out.lower() or "cannot connect" in out.lower():
            raise AdbError(f"adb connect {host_port} failed: {out}")
        return out

    async def disconnect_wireless(self, host_port: str) -> str:
        rc, out = await self._run_adb_cli("disconnect", host_port)
        if rc != 0:
            raise AdbError(f"adb disconnect {host_port} failed: {out}")
        return out

    async def pair_wireless(self, host_port: str, pairing_code: str) -> str:
        rc, out = await self._run_adb_cli("pair", host_port, pairing_code)
        if rc != 0 or "failed" in out.lower():
            raise AdbError(f"adb pair {host_port} failed: {out}")
        return out

    async def push(self, serial: str, local_path: str, remote_path: str) -> str:
        rc, out = await self._run_adb_cli("-s", serial, "push", local_path, remote_path)
        if rc != 0:
            raise AdbError(f"adb push failed: {out}")
        return out
