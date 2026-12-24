"""Tests for Termux-specific host utilities, governor battery awareness, ncnn Unix socket detector, and Node launcher."""

from __future__ import annotations

import json
import os
import pathlib
import socket
import tempfile
import threading
import unittest

from nexus_engine.device.governor import ResourceGovernor
from nexus_engine.device.termux_host import read_battery_status
from nexus_engine.doctor import run_doctor
from nexus_engine.vision.detector import PluggableUiDetector


class TestTermuxHostAndDetector(unittest.TestCase):
    def test_doctor_termux_edition_fields(self) -> None:
        doc = run_doctor()
        self.assertEqual(doc["host"]["edition"], "termux-arm64")
        self.assertIn("battery", doc)
        self.assertIn("prefix_tmp_writable", doc["ipc"])

    def test_battery_and_governor_status(self) -> None:
        bat = read_battery_status()
        self.assertIn(bat.source, bat.to_dict()["source"])
        gov = ResourceGovernor()
        st = gov.status()
        self.assertIn("battery", st)
        self.assertIn("low_battery_pct", st)

    def test_ncnn_unix_socket_detector_roundtrip(self) -> None:
        tmp_base = os.environ.get("PREFIX", "") + "/tmp"
        if not os.path.isdir(tmp_base):
            tmp_base = tempfile.gettempdir()
        with tempfile.TemporaryDirectory(dir=tmp_base) as td:
            sock_path = str(pathlib.Path(td) / "ncnn.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)

            def _serve_once() -> None:
                conn, _ = srv.accept()
                with conn:
                    raw = conn.recv(65536).decode("utf-8").strip()
                    req = json.loads(raw)
                    assert req["op"] == "detect"
                    resp = {
                        "ok": True,
                        "boxes": [{"x0": 10, "y0": 20, "x1": 90, "y1": 50, "conf": 0.94, "cls": "button", "label": "Next"}],
                    }
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

            t = threading.Thread(target=_serve_once, daemon=True)
            t.start()
            try:
                det = PluggableUiDetector(backend="auto", ncnn_socket=sock_path)
                self.assertEqual(det.backend, "ncnn_socket")
                res = det.detect(b"\x80" * (16 * 16), 16, 16, "gray")
                self.assertEqual(res.backend, "ncnn_socket")
                self.assertEqual(len(res.detections), 1)
                self.assertEqual(res.detections[0].label, "Next")
            finally:
                t.join(timeout=2.0)
                srv.close()


if __name__ == "__main__":
    unittest.main()
