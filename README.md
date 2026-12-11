![Multinode SDR Chat Network Banner](docs/banner.jpeg)

# Multinode SDR Chat Network (EN2130 Communication Design Project)

A 4-node wireless communication and desktop chat system built in **GNU Radio** and **PyQt6**, enabling 2 to 4 laptops equipped with **ANTSDR E200** (AD9361) software-defined radios to exchange encrypted text, images, audio, video, and voice notes over the air without internet or cellular infrastructure.

> **Module:** EN2130 Communication Design Project
>
> **Institution:** Department of Electronic and Telecommunication Engineering, University of Moratuwa

## Team Members

| Name | Index Number |
| ----- | ----- |
| HETTIARACHCHI N.L.L. | 240229B |
| HETTIGE D.H.T.D. | 240232D |
| KOTHALAWALA D.H. | 240356K |
| WICKRAMARACHCHI D.M | 240707N |

## Screenshots

### Group Chat with Voice Notes & Media Transfer
![SDR Chat Group Demo](docs/demo_chat_1.jpeg)

### Over-the-Air Image & Flowgraph Sharing
![SDR Chat Media Sharing](docs/demo_chat_2.jpg)

## System Architecture & Features

### Physical & Data Link Layer (GNU Radio)

- **Modulation & RF:** Differential QPSK over the air at **432 MHz** (2 Msps, 4 samples per symbol; exact parameters configured in `Final.grc`).
- **Channel Access (TDMA):** 4 nodes share a single frequency using 4 time-division slots of 1 second each. All participating laptops must have synchronized system clocks.
- **Custom Framing & ARQ:** Custom Python framing/deframing blocks implementing addressing, sequence numbers, CRC-8 error detection, message chunking, Stop-and-Wait ACK-based delivery, and duplicate suppression.
- **Addressing:** Supports both **unicast** (to a specific node) and **broadcast** (to all active nodes), with a single-frame payload limit of **65,025 bytes** (`255 × 255`).

### Security & Transport (`chat_app.py`)

- **Authenticated Encryption:** Payloads are encrypted using **HMAC-SHA256 in counter mode** with a random 12-byte nonce per message, and protected by an **8-byte HMAC-SHA256 signature** over the 11-byte `SDRC` binary envelope.
- **Shared Group Key:** Configured via `~/Documents/data/key.txt` (falls back to a built-in default key if absent). A 4-character **key fingerprint** is displayed in the window title and chat header so all nodes can verify they share the same key.
- **Multi-Part Large File Transfer:** Files exceeding one radio frame are automatically split into up to **50 parts** (60,000 bytes/part, up to **3 MB** total) and reassembled on the receiver with a live progress bar. Standard text messages can interleave between file parts.

### Desktop Chat Application (PyQt6)

- **Rich Media Support & Automatic Compression:**
  - **Images:** EXIF-rotated, resized (max 800 px), and JPEG-compressed to fit within ~60 KB.
  - **Voice Notes:** Recorded in-app and encoded as **8 kHz mono µ-law WAV** (`ffmpeg`, no external Codec2 binary required) with high-pass/low-pass filtering, noise reduction, and dynamic normalization.
  - **Audio Clips:** Compressed to mono **Opus** (with AAC fallback), trimmed to 180 s max.
  - **Video Clips:** Transcoded to 144p H.264/AAC MP4 at 10 fps, trimmed to 30 s max.
- **Modern-Inspired UI:** Dark and Light themes, customizable chat wallpaper, per-node color-coded avatars, contact renaming, unread message badges, persistent chat history (`history_<node>.jsonl`), and organized sent/received media folders.
- **Delivery Status Ticks:** `🕓` Queued → `✓` Picked up by radio → `✓✓` Delivered (ACKed) → `✗` Failed (double-click to resend).
- **Hardware & Node Guards:** Detects whether the GNU Radio flowgraph is running (`node_identity.txt`, `tx_status.txt`) and warns if the running flowgraph's node ID does not match the chat app's selected node.

## Node IDs

| Node ID | Device Name |
| ----- | ----- |
| 10 | A |
| 11 | B |
| 12 | C |
| 13 | D |
| 255 | Broadcast (All Nodes) |

## Requirements

- **OS:** Ubuntu Linux (developed and tested on GNU Radio 3.10.9.2 with `gr-iio` blocks)
- **Hardware:** 2 to 4 **ANTSDR E200** (or compatible AD9361-based SDRs reachable from GNU Radio)
- **Python 3 Packages:** `PyQt6`, `pillow` (`pip install PyQt6 pillow`)
- **System Tools:** `ffmpeg` (for voice notes, audio, and video compression: `sudo apt install ffmpeg`)
- **Time Sync:** Working NTP/clock synchronization on every laptop (`start_node.sh` enables and waits for time sync)

## Setup & Usage

Perform these steps on each laptop:

1. Extract the release package (`zygen_1.1(final)`) into your `~/Documents` folder.
2. Move the `data` folder so it sits directly at `~/Documents/data`.
3. Open `Final.grc` in **GNU Radio Companion**.
4. Set the **Node ID** for this laptop (see table above) and verify the **File Sink** path points to `~/Documents/data/received.bin`.
5. Copy `chat_app.py` and `start_node.sh` from `data` to your home directory (or run them directly from there).
6. Optional: Create `~/Documents/data/key.txt` with a shared secret phrase (identical on all laptops) for private encrypted chats.
7. Connect the ANTSDR E200 and **start the flowgraph** in GNU Radio Companion.
8. Launch the chat application from a terminal:

   ```bash
   chmod +x start_node.sh
   ./start_node.sh
   ```

9. Select the node letter (`A`, `B`, `C`, or `D`) matching the Node ID configured in `Final.grc`.

## Repository Layout

| Path | Description |
| ----- | ----- |
| `zygen_1.1/data/` | Final integrated system: `Final.grc`, `chat_app.py`, and `start_node.sh` |
| `simplex/` | One-way link prototypes and early development versions |
| `duplex/` | Two-way link and TDMA/ARQ development versions |
| `simulation/` | Loopback simulations without physical SDR hardware |
| `chatapp/` | Iterative development versions of the PyQt6 chat interface |
| `samples/` | Sample test images, audio, and video files |
| `docs/` | [Project presentation](docs/Presentation.pdf), documentation banner (`banner.jpeg`), and UI screenshots (`demo_chat_1.jpg`, `demo_chat_2.jpg`) |
| `README.md` | Project documentation |

Older packages (`zygen_1.0`, `zygen_1.1(final)`) are available on the **GitHub Releases** page.

## Troubleshooting

- **Nodes cannot hear each other:** Verify that the Node ID in `Final.grc` matches the letter selected in `chat_app.py`, every laptop has a unique Node ID, and system clocks are synchronized for TDMA slot alignment.
- **Messages rejected (wrong signature warning):** Ensure all nodes have the exact same `~/Documents/data/key.txt` (compare the 4-character key fingerprint `🔑` in the window title).
- **Voice notes, audio, or video fail to send:** Confirm `ffmpeg` is installed (`which ffmpeg`) and that `pillow` is installed for images.
- **Messages never arrive:** Check that the GNU Radio File Sink writes to `~/Documents/data/received.bin` and that the flowgraph is running before sending.
