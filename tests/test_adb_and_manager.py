"""Tests for pure-Python async ADB TCP client (against loopback mock server) and DeviceManager."""

from __future__ import annotations

import asyncio
import unittest

from nexus_engine.device.manager import DeviceManager
from nexus_engine.transport.adb_client import AdbClient


def _adb_reply(text: str) -> bytes:
    raw = text.encode("utf-8")
    return b"OKAY" + f"{len(raw):04x}".encode("ascii") + raw


class TestAdbAndManager(unittest.TestCase):
    def test_adb_tcp_protocol_list_and_shell(self) -> None:
        async def _run() -> None:
            async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                len_hex = await reader.readexactly(4)
                cmd = (await reader.readexactly(int(len_hex.decode("ascii"), 16))).decode("utf-8")
                if cmd == "host:version":
                    writer.write(_adb_reply("0029"))
                elif cmd == "host:devices-l":
                    body = (
                        "R5CR123456A device product:dm3q model:SM_S918B transport_id:1\n"
                        "192.168.1.50:5555 device model:Pixel_8 transport_id:2\n"
                    )
                    writer.write(_adb_reply(body))
                elif cmd.startswith("host:transport:"):
                    writer.write(b"OKAY")
                    lh2 = await reader.readexactly(4)
                    sub = (await reader.readexactly(int(lh2.decode("ascii"), 16))).decode("utf-8")
                    if sub.startswith("shell:"):
                        writer.write(b"OKAYecho_ok\n")
                await writer.drain()
                writer.close()
                await writer.wait_closed()

            server = await asyncio.start_server(_handler, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                adb = AdbClient("127.0.0.1", port)
                self.assertEqual(await adb.server_version(), 0x29)
                devices = await adb.list_devices()
                self.assertEqual(len(devices), 2)
                self.assertEqual(devices[0].connection_type, "usb")
                self.assertEqual(devices[1].connection_type, "wireless")
                self.assertEqual((await adb.shell("R5CR123456A", "echo hi")).strip(), "echo_ok")

                mgr = DeviceManager(adb=adb)
                s1 = mgr.register_session("R5CR123456A")
                s2 = mgr.register_session("192.168.1.50:5555")
                self.assertIsNot(s1.vse, s2.vse)
                disc = await mgr.discover_adb()
                self.assertTrue(disc["adb_reachable"])
                self.assertEqual(len(disc["devices"]), 2)
                self.assertTrue(all(d["managed"] for d in disc["devices"]))
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
