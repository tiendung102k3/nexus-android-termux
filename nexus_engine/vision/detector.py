"""Termux UI Element Detector adapter (zero-dep Tier-1 geometry + optional ncnn Unix socket sidecar)."""

from __future__ import annotations

import base64
import json
import os
import pathlib
import socket
from dataclasses import dataclass
from typing import Any

from nexus_engine.vision.tier1 import propose_ui_regions
from nexus_engine.vision.tracker import Detection


@dataclass(frozen=True, slots=True)
class DetectorResult:
    backend: str
    detections: list[Detection]
    note: str | None = None


def detect_available_detector_backend(ncnn_socket: str | None = None) -> str:
    sock_path = ncnn_socket or os.environ.get("NEXUS_NCNN_SOCKET", "")
    if sock_path and pathlib.Path(sock_path).exists():
        return "ncnn_socket"
    return "tier1_geometry"


class PluggableUiDetector:
    """Termux-first UI detector: built-in Tier-1 geometry or optional external C++ ncnn UDS worker."""

    def __init__(self, backend: str = "auto", model_path: str | None = None, ncnn_socket: str | None = None) -> None:
        self.ncnn_socket = ncnn_socket or os.environ.get("NEXUS_NCNN_SOCKET")
        self.backend = detect_available_detector_backend(self.ncnn_socket) if backend == "auto" else backend
        self.model_path = model_path

    def info(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "ncnn_socket": self.ncnn_socket,
            "model_path": self.model_path,
            "agpl_free": True,
            "recommended_mit_model": "Microsoft OmniParser icon_detect_v3 (MIT / YOLOv9-E -> onnx2ncnn)",
        }

    def _detect_via_ncnn_socket(self, frame_data: bytes, width: int, height: int, pix_fmt: str) -> DetectorResult:
        if not self.ncnn_socket or not pathlib.Path(self.ncnn_socket).exists():
            raise FileNotFoundError(f"ncnn Unix socket not found: {self.ncnn_socket}")
        req = {
            "op": "detect",
            "width": width,
            "height": height,
            "pix_fmt": pix_fmt,
            "data_b64": base64.b64encode(frame_data).decode("ascii"),
        }
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(3.0)
            s.connect(self.ncnn_socket)
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                buf = s.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
        resp = json.loads(b"".join(chunks).decode("utf-8").splitlines()[0])
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", "ncnn worker failed"))
        dets = [
            Detection(
                x0=float(b["x0"]),
                y0=float(b["y0"]),
                x1=float(b["x1"]),
                y1=float(b["y1"]),
                conf=float(b.get("conf", 0.8)),
                kind=str(b.get("cls", "ui_element")),
                label=str(b.get("label", "")),
            )
            for b in resp.get("boxes", [])
        ]
        return DetectorResult(backend="ncnn_socket", detections=dets)

    def detect(self, frame_data: bytes, width: int, height: int, pix_fmt: str = "gray") -> DetectorResult:
        if self.backend == "ncnn_socket":
            return self._detect_via_ncnn_socket(frame_data, width, height, pix_fmt)

        props = propose_ui_regions(frame_data, width, height, pix_fmt=pix_fmt)
        dets = [
            Detection(
                x0=float(p.x),
                y0=float(p.y),
                x1=float(p.x + p.w),
                y1=float(p.y + p.h),
                conf=p.conf,
                kind=p.kind,
            )
            for p in props
        ]
        return DetectorResult(
            backend="tier1_geometry",
            detections=dets,
            note="Using built-in zero-dep Tier-1 geometric UI proposer (connect NEXUS_NCNN_SOCKET for ncnn).",
        )
