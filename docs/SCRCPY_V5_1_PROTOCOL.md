# scrcpy v5.1 Wire Protocol Notes (Verified)

All constants in `nexus_engine/protocol/scrcpy_wire.py` were verified directly against `Genymobile/scrcpy` tag `v5.1`:
- `ControlMessage.java`
- `ControlMessageReader.java`
- `DeviceMessageWriter.java`
- `Binary.java`
- `Streamer.java`
- `VideoCodec.java`
- `DesktopConnection.java`

## Key Differences vs Legacy v2/v3
1. **Video stream header is 4 bytes (`codec_id`), NOT 12 bytes.**
   - `H264 = 0x68323634`, `H265 = 0x68323635`, `AV1 = 0x00617631`, `VP8 = 0x00767038`, `VP9 = 0x00767039`.
2. **Dynamic session metadata packet:** 12 bytes with `PACKET_FLAG_SESSION` (`1 << 63`) set:
   - `[uint32 flags (0x80000000 | is_client_resize)] [uint32 width] [uint32 height]`
3. **Media packet metadata header:** 12 bytes:
   - `[uint64 pts_and_flags]` (`bit 62 = config`, `bit 61 = keyframe`) `[uint32 packet_size]`
4. **Control messages (0..22):**
   - `TYPE_START_APP (16)` uses a **1-byte** UTF-8 length prefix (`parseString(1)`).
   - `TYPE_INJECT_TEXT (1)`, `TYPE_SET_CLIPBOARD (9)`, and `TYPE_SCAN_FILE (22)` use a **4-byte** UTF-8 length prefix.
   - `TYPE_INJECT_SCROLL_EVENT (3)` encodes `hScroll` / `vScroll` as signed 16-bit fixed-point in range `[-16.0, 16.0]`.
   - `TYPE_INJECT_TOUCH_EVENT (2)` encodes `pressure` as unsigned 16-bit fixed-point (`0xffff -> 1.0`).
   - `TYPE_RESIZE_DISPLAY (21)` takes `[uint16 width][uint16 height]`.
   - `TYPE_SCAN_FILE (22)` takes a 4-byte length-prefixed path string.
5. **Unicode Input Strategy:**
   - Pure ASCII → `TYPE_INJECT_TEXT` (fast, zero clipboard side effects).
   - Unicode (Vietnamese diacritics, emoji, CJK) → `TYPE_SET_CLIPBOARD(sequence, text, paste=True)` (native scrcpy path).
