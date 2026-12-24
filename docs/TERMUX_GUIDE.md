# Termux ARM64 Host Setup & Operations Guide

## 1. Host Prerequisites
```bash
pkg update && pkg upgrade
pkg install python nodejs ffmpeg android-tools
# Optional ROI OCR on Termux:
pkg install tesseract
```

## 2. Connecting Target Android Devices (No Root Required)

### Option A — Wireless Debugging (Android 11+)
1. On the target Android phone: **Developer options → Wireless debugging → Pair device with pairing code**.
2. In Termux:
   ```bash
   adb pair <TARGET_IP>:<PAIR_PORT> <PAIRING_CODE>
   adb connect <TARGET_IP>:<CONNECT_PORT>
   python3 -m nexus_engine devices
   ```

### Option B — USB-C OTG Cable
- Connect the two Android devices with a USB-C data cable and accept the RSA debugging fingerprint prompt on the target device.

## 3. Keeping Long Sessions Stable on Termux
- **Prevent Doze sleep:** `termux-wake-lock` (requires Termux:API or Termux permissions).
- **Phantom Process Killer (Android 12+):** If Android kills background child processes when screen is off, disable phantom process monitoring on the host phone or keep Termux in the foreground / battery unrestricted.
- **Thermal & Battery Governor:** `ResourceGovernor` automatically steps down streaming budgets (e.g. `720p @ 20fps` or `540p @ 10fps`) when battery <= 20% (unplugged), available RAM < 1000 MB, or thermal >= 44 °C.

## 4. Compatibility Verified on Android 13 ARM64
- **Python 3.14.10** + **Node.js v24.24.0**: zero external pip/npm runtime dependencies required for core operation.
- **FFmpeg 9.1**: headless CLI FFmpeg cannot register Android MediaCodec JNI JVM (`No Java virtual machine has been registered`); Nexus probes this automatically and uses ARM NEON `h264` (`~139 FPS` at `720x1280`).
- **IPC:** Avoids `/dev/shm` (not always writable on Termux); uses `$PREFIX/tmp` file-backed `mmap` or Unix Domain Sockets (`NEXUS_NCNN_SOCKET`).
