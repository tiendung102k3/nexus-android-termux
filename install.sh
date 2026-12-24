#!/usr/bin/env bash
set -euo pipefail

echo "=== Nexus Android Termux (Python + Node.js) Installer ==="
pkg update
pkg install python nodejs ffmpeg android-tools

# Optional Termux OCR (uncomment or install manually if needed):
# pkg install tesseract

if [ ! -f "assets/scrcpy/scrcpy-server-v5.1" ]; then
  python3 scripts/download_scrcpy_server.py
fi

echo "Running Termux capability probe..."
python3 -m nexus_engine doctor

echo ""
echo "Ready! Quick commands:"
echo "  MCP stdio           : python3 -m nexus_engine serve"
echo "  MCP HTTP + Dashboard: npm start  (or python3 -m nexus_engine up)"
echo "  MCP HTTP only       : python3 -m nexus_engine serve-http --port 8765"
echo "  Dashboard only      : python3 -m nexus_engine dashboard --port 8780"
echo "  Keep CPU awake      : termux-wake-lock"
