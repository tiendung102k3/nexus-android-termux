# Nexus Android Termux (`v0.3.0`)

A dedicated **Android Control MCP Engine for Termux ARM64**, built on **Python 3.11+ & Node.js 20+** with zero mandatory third-party dependencies and zero native compilation required.

Use one Android device running Termux as a low-latency AI automation host to control target Android devices (non-root) over USB-C OTG or Wireless ADB.

- **No Android Accessibility Service APK required.**
- **No screenshot or XML dump required after every action.**
- **Zero Rust / C++ compilation needed on Termux.**

---

## Install on Termux ARM64

### Option 1 — Download the Release Tarball (Recommended)

```bash
curl -fsSLO https://github.com/tiendung102k3/nexus-android-termux/releases/download/v0.3.0/nexus-android-termux-v0.3.0.tar.gz
tar -xzf nexus-android-termux-v0.3.0.tar.gz
cd nexus-android-termux
bash install.sh
```

### Option 2 — Clone from GitHub

```bash
git clone https://github.com/tiendung102k3/nexus-android-termux.git
cd nexus-android-termux
bash install.sh
```

> Tip: Run `termux-wake-lock` for unattended sessions so Android Doze does not throttle background execution.

---

## Usage

```bash
# 1. Inspect Termux ARM64 environment (RAM, battery, FFmpeg, ADB, Node, IPC, scrcpy-server)
python3 -m nexus_engine doctor

# 2. List attached USB-OTG & Wireless ADB devices
python3 -m nexus_engine devices

# 3. Start MCP Server over stdio (Claude, Cursor, CLI agents)
python3 -m nexus_engine serve

# 4. Start Streamable HTTP MCP + Optional Node.js Web Dashboard together
npm start
# (or: python3 -m nexus_engine up --mcp-port 8765 --dash-port 8780)

# Or run them separately:
python3 -m nexus_engine serve-http --host 127.0.0.1 --port 8765
python3 -m nexus_engine dashboard --host 127.0.0.1 --port 8780 --mcp-url http://127.0.0.1:8765/mcp
```

---

## Architecture (Python + Node.js on ARM64)

- **Python Core (`nexus_engine/`)**:
  - **Pinned `scrcpy v5.1` Binary Protocol** (`protocol/scrcpy_wire.py`, `transport/scrcpy_session.py`): 4-byte codec header (`H264`/`H265`/`AV1`), 12-byte dynamic `SessionMeta`/`FrameMeta`, `START_APP`, `SCAN_FILE`, fixed-point scroll `[-16, 16]`, bidirectional `CLIPBOARD`/`ACK_CLIPBOARD`, smart ASCII vs Unicode/emoji clipboard-paste text routing.
  - **Async ADB Smartsocket Client** (`transport/adb_client.py`): direct `127.0.0.1:5037` protocol for USB-OTG & Wireless ADB (`pair` / `connect` / `track-devices`).
  - **FFmpeg Streaming Decoder + Drop-Oldest Ring Buffer** (`media/`): auto-probes `h264_mediacodec` vs ARM NEON SW `h264` fallback.
  - **Event-Driven 5-Tier Vision Pipeline** (`vision/`):
    - **Tier 0**: zero-dep block diff, dirty ROIs, 64-bit dHash, blank/`FLAG_SECURE`, dialog scrim, soft keyboard band, scroll shift.
    - **Tier 1**: template matching, cyclic spinner motion detector, geometric UI region proposer, FFmpeg JPEG crop snapshots.
    - **Tier 2**: pure-Python MIT **ByteTrack** (two-stage high/low confidence recovery), priority `InferenceScheduler`, optional external `ncnn` Unix socket sidecar (`NEXUS_NCNN_SOCKET`).
    - **Tier 3**: ROI-only `tesseract` OCR (`pkg install tesseract`).
    - **Tier 4**: lazy on-demand `openatx/uiautomator2` v3.x bridge + filtered XML parser + element fusion (`u2_bridge/`).
  - **Visual State Engine & Continuous Executor** (`state/`, `executor/`): `tap`, eased Bezier `swipe`, `type_text`, `press_key`, `launch_app`, `back`, `wait_state`, `tap_target`, `assert_state`, `scroll_until`, `conditional`, `extract_state`, pause/resume/cancel, `SafetyPolicy`, AI escalation packets.
  - **Termux Resource Governor & Host Helpers** (`device/termux_host.py`, `device/governor.py`): adapts streaming FPS/resolution based on RAM, thermal zones, and battery level.
  - **MCP Servers** (`mcp/`): zero-dep `stdio` (JSON-RPC 2.0) and `Streamable HTTP` (`POST /mcp` with loopback Host guard and optional Bearer auth).
- **Node.js Layer (`dashboard/`, `scripts/nexus-up.mjs`)**:
  - Zero-dependency Node.js 20+ ESM Web Dashboard (SSE telemetry, opt-in JPEG snapshot viewer, allowlisted control proxy) — completely optional and decoupled from MCP.
  - Node.js process supervisor (`npm start` / `scripts/nexus-up.mjs`) managing HTTP MCP + Dashboard lifecycles cleanly.

---

## Verified Tests & ARM64 Benchmarks

Measured on **Android 13 ARM64 (8 cores, 3.7 GB RAM, Python 3.14.10, Node v24.24.0, FFmpeg 9.1)**:

- **Test Suite:** **`34/34` passed in `8.183s`** (`npm test` / `python3 -m unittest discover -s tests -v`).
- **Component Benchmarks** (`benchmarks/results_android_arm64.json`):
  - `INJECT_TOUCH_EVENT` wire pack: **`4.40 µs/op`** (**227,239 ops/s**); `encode_text_smart`: **`2.39 µs/op`**.
  - FFmpeg `720×1280` H.264 decode: **`149.4 FPS`** (`sw_cpu` `h264` ARM NEON) / **`149.7 FPS`** (`hw_auto` fallback).
  - Pure-Python Tier-0 Vision: `96×170` stride 2 mean **`10.10 ms`** (**`99.0 FPS`**); `160×284` stride 4 mean **`14.10 ms`** (**`70.9 FPS`**).
- **Multi-Device Soak Benchmark** (`benchmarks/soak_results_android_arm64.json`):
  - 3 concurrent device sessions × 120 frames (`360` total): **`68.0` aggregate FPS** (`mean 14.69 ms`, `p50 14.42 ms`, `p95 16.26 ms`, `p99 18.13 ms`).
  - Event-driven gating: `360` Tier-0 runs vs `3` Tier-2 runs (**`0.83%` trigger rate — `99.17%` heavy frames skipped**).
  - Peak RSS: `27.43 MB → 27.57 MB` (**`+0.14 MB` delta**).

---

## Local Packaging & Release

```bash
python3 -m unittest discover -s tests -v
python3 benchmarks/run_benchmarks.py
python3 benchmarks/run_soak_benchmark.py
python3 scripts/build_tarball.py
(cd dist && sha256sum -c SHA256SUMS.txt)
```

## Documentation
- [docs/TERMUX_GUIDE.md](docs/TERMUX_GUIDE.md) — Termux ARM64 setup, Wireless/USB-OTG ADB, Doze & thermal tuning
- [docs/SCRCPY_V5_1_PROTOCOL.md](docs/SCRCPY_V5_1_PROTOCOL.md) — Verified `scrcpy v5.1` wire protocol notes

## License
MIT — see [LICENSE](LICENSE).
