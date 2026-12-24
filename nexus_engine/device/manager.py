"""Multi-device session supervisor managing USB and Wireless ADB targets."""

from __future__ import annotations

from typing import Any

from nexus_engine.device.session import DeviceSession, StreamProfile
from nexus_engine.executor.policy import SafetyPolicy
from nexus_engine.transport.adb_client import AdbClient, AdbError


class DeviceManager:
    def __init__(self, adb: AdbClient | None = None, default_policy: SafetyPolicy | None = None) -> None:
        self.adb = adb or AdbClient()
        self.default_policy = default_policy or SafetyPolicy()
        self._sessions: dict[str, DeviceSession] = {}

    def register_session(
        self,
        device_id: str,
        screen_width: int = 1080,
        screen_height: int = 2400,
        profile: StreamProfile | None = None,
    ) -> DeviceSession:
        if device_id in self._sessions:
            return self._sessions[device_id]
        session = DeviceSession(
            device_id=device_id,
            screen_width=screen_width,
            screen_height=screen_height,
            profile=profile,
            policy=self.default_policy,
        )
        self._sessions[device_id] = session
        return session

    def get(self, device_id: str) -> DeviceSession | None:
        return self._sessions.get(device_id)

    def remove(self, device_id: str) -> bool:
        return self._sessions.pop(device_id, None) is not None

    def list_sessions(self) -> list[dict[str, Any]]:
        return [s.health() for s in self._sessions.values()]

    async def discover_adb(self) -> dict[str, Any]:
        """Query ADB server for connected USB & Wireless targets."""
        try:
            devices = await self.adb.list_devices()
        except AdbError as exc:
            return {"adb_reachable": False, "error": str(exc), "devices": []}
        return {
            "adb_reachable": True,
            "devices": [
                {
                    "serial": d.serial,
                    "state": d.state,
                    "connection": d.connection_type,
                    "model": d.model,
                    "product": d.product,
                    "managed": d.serial in self._sessions,
                }
                for d in devices
            ],
        }

    def metrics_summary(self) -> dict[str, Any]:
        return {
            "managed_devices": len(self._sessions),
            "sessions": self.list_sessions(),
            "policy": self.default_policy.to_dict(),
        }
