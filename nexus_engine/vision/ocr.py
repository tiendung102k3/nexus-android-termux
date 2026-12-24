"""Termux ROI-Only OCR adapter powered by `tesseract` (`pkg install tesseract`)."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

from nexus_engine.vision.tier1 import encode_jpeg_snapshot


@dataclass(frozen=True, slots=True)
class OcrResult:
    backend: str
    available: bool
    text: str
    lines: list[str]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "available": self.available,
            "text": self.text,
            "lines": self.lines,
            "error": self.error,
        }


def detect_ocr_backend() -> str:
    return "tesseract" if shutil.which("tesseract") else "unavailable"


class RoiOcrEngine:
    """Runs OCR strictly on cropped target/dirty ROIs on Termux ARM64."""

    def __init__(self, backend: str = "auto", lang: str = "vie+eng") -> None:
        self.backend = detect_ocr_backend() if backend == "auto" else backend
        self.lang = lang

    def read_region(
        self,
        frame_data: bytes,
        width: int,
        height: int,
        pix_fmt: str = "gray",
        roi: tuple[int, int, int, int] | None = None,
    ) -> OcrResult:
        if self.backend == "unavailable":
            return OcrResult(
                backend="unavailable",
                available=False,
                text="",
                lines=[],
                error="Tesseract not installed on Termux (run `pkg install tesseract`).",
            )
        if self.backend == "tesseract":
            tess = shutil.which("tesseract")
            if not tess:
                return OcrResult("tesseract", False, "", [], "tesseract executable missing")
            img_bytes = encode_jpeg_snapshot(frame_data, width, height, pix_fmt=pix_fmt, crop=roi, quality=2)
            proc = subprocess.run(
                [tess, "stdin", "stdout", "-l", self.lang, "--psm", "6"],
                input=img_bytes,
                capture_output=True,
                timeout=10.0,
                check=False,
            )
            if proc.returncode != 0:
                return OcrResult("tesseract", True, "", [], proc.stderr.decode("utf-8", errors="replace").strip()[:200])
            text = proc.stdout.decode("utf-8", errors="replace").strip()
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            return OcrResult("tesseract", True, text, lines)

        return OcrResult(self.backend, False, "", [], f"Unknown Termux OCR backend: {self.backend}")
