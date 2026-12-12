![Multinode SDR Chat Network Banner](docs/banner.jpeg)

# Multinode Duplex SDR Chat Network (EN2130 Communication Design Project)

A 4-node wireless communication and desktop chat system built in **GNU Radio** and **PyQt6** by **Team Zygen**, enabling 2 to 4 laptops equipped with **ANTSDR E200 / PlutoSDR** (AD9361) software-defined radios to exchange encrypted text, images, audio, video, and voice notes over the air without internet or cellular infrastructure.

> **Module:** EN2130 Communication Design Project  
> **Team:** Team Zygen  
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

## How It Works

### End-to-End Architecture (Sender ↔ SDR ↔ Receiver)

```mermaid
flowchart LR
    subgraph TX["Node C (12) — Sender"]
        direction TB
        TX_APP["Chat App (Python, PyQt6)"]
        TX_IPC["message.bin / tx_status.txt"]
        TX_GR["GNU Radio Flow Graph (Framer + Modulator / Demodulator + Deframer)"]
        TX_SDR["ANTSDR E200 / PlutoSDR (432 MHz)"]
        TX_APP -->|"Writes payload"| TX_IPC
        TX_IPC -->|"Reads message"| TX_GR
        TX_GR -->|"Updates ACK status"| TX_IPC
        TX_IPC -->|"Delivery ticks"| TX_APP
        TX_GR --> TX_SDR
    end

    subgraph RX["Node A (10) — Receiver"]
        direction TB
        RX_APP["Chat App (Python, PyQt6)"]
        RX_IPC["received.bin"]
        RX_GR["GNU Radio Flow Graph (Demodulator + Deframer)"]
        RX_SDR["ANTSDR E200 / PlutoSDR (432 MHz)"]
        RX_SDR --> RX_GR
        RX_GR -->|"Writes verified bytes"| RX_IPC
        RX_IPC -->|"Decrypts & displays"| RX_APP
    end

    TX_SDR -->|"Data Frames (DQPSK 1 Mbit/s)"| RX_SDR
    RX_SDR -->|"ACK Frames"| TX_SDR
```

### 4-Second Synchronized TDMA Cycle

```mermaid
flowchart LR
    S0["Slot 0: Node A (0.1s - 0.9s) | 0.1s guard edges"]
    S1["Slot 1: Node B (1.1s - 1.9s) | 0.1s guard edges"]
    S2["Slot 2: Node C (2.1s - 2.9s) | 0.1s guard edges"]
    S3["Slot 3: Node D (3.1s - 3.9s) | 0.1s guard edges"]
    CFG["Active Duty Cycle: 0.8 s/slot (20%) | Slot Capacity: 100,000 Bytes/slot | 432 MHz TDD"]

    S0 --> S1 --> S2 --> S3 --> CFG
```

### Slot Burst Layout & Radio Frame Format

```mermaid
flowchart TB
    subgraph BURST["0.8s Transmit Window Sequence (Paced at 125,000 Bytes/s)"]
        direction LR
        B1["16 ms Lead-In (2048B PRBS Lock)"]
        B2["ACK Group (ACKs + 0x03 Ping)"]
        B3["8 Data Frames (Up to 255B Payload Each)"]
        B4["ACK Group (Repeats Every 8 Frames)"]
        B1 --> B2 --> B3 --> B4
    end

    subgraph FRAME["Radio Layer Frame Format"]
        direction LR
        F1["4B Warmup"]
        F2["4B 'SYNC' Tag"]
        F3["7-Byte Header (TYPE | SRC | DEST | SEQ | IDX | TOT | LEN)"]
        F4["Encrypted SDRC Chunk (0-255 Bytes)"]
        F5["1B CRC-8"]
        F1 --> F2 --> F3 --> F4 --> F5
    end
```

## System Architecture & Functional Blocks

### 1. End-to-End Data Flow
1. **Desktop App (`chat_app.py`):** Compresses and encrypts user messages/media into an `SDRC` binary envelope and writes it to `~/Documents/data/message.bin`.
2. **GNU Radio TX (`Live Message Framer` → `Constellation Modulator` → `PlutoSDR Sink`):** Reads `message.bin`, segments payloads into 255-byte chunks with CRC-8 and headers, modulates via DQPSK, and transmits over **432 MHz** during the node's assigned TDMA slot (updating `tx_status.txt` for delivery ticks).
3. **GNU Radio RX (`PlutoSDR Source` → Recovery Chain → `Frame Deframer`):** Recovers carrier, timing, multipath ISI, and phase, validates CRC-8, votes on multi-chunk frames, sends ACKs back over the air, and writes verified payloads to `~/Documents/data/received.bin`.
4. **Desktop App Receiver:** Reads `received.bin`, verifies the 8-byte HMAC-SHA256 tag, decrypts the payload, reassembles multi-part files, and displays the message in the chat UI.

### 2. 4-Second Synchronized TDMA Cycle & Frame Anatomy
- **TDMA Scheduling:** 4 nodes share **432 MHz TDD** using 1-second time slots synchronized via internal clocks (as well as NTP):
  - **Slot 0 (Node A):** `0.1 s – 0.9 s` | **Slot 1 (Node B):** `1.1 s – 1.9 s`
  - **Slot 2 (Node C):** `2.1 s – 2.9 s` | **Slot 3 (Node D):** `3.1 s – 3.9 s`
  - Each slot uses **0.1 s guard edges** (`0.8 s` active transmit window, 20% duty cycle) with **100,000 bytes/slot** capacity paced at 125,000 bytes/s.
- **Slot Burst Layout:** `16 ms Lead-In (2048-byte PRBS Lock)` → `ACK Group (ACKs + 0x03 Ping)` → `8 Data Frames (up to 255 B payload each)` → `ACK Group` (repeats every 8 frames).
- **Radio Layer Frame Format:** `4 B Warmup` | `4 B 'SYNC' Tag` | `7 B Header (TYPE | SRC | DEST | SEQ | IDX | TOT | LEN)` | `0–255 B Encrypted SDRC Chunk` | `1 B CRC-8`.

### 3. GNU Radio TX/RX Signal Processing Blocks
| Stage | Functional Block | Purpose |
| :--- | :--- | :--- |
| **TX Framing** | `Live Message Framer` | Reads `message.bin`, manages TDMA slot timing, Stop-and-Wait ARQ, and `tx_status.txt` |
| **TX Modulation** | `Constellation Modulator` + `Multiply Const` | Differential QPSK modulation (2 MSPS, 4 samples/symbol, **1 Mbit/s**, 7–15 m indoor range) |
| **RF Interface** | `PlutoSDR Sink` / `PlutoSDR Source` | Transmits and receives I/Q samples at **432 MHz** (750 kHz RF bandwidth) |
| **Coarse Freq Sync** | `FLL Band-Edge` | Centers 1–3 kHz crystal frequency offsets per TDMA slot |
| **Timing Recovery** | `Polyphase Clock Sync` (PFB) | Interpolates exact symbol timing peaks using RRC filter taps |
| **Equalization** | `CMA Linear Equalizer` (15 taps) | Cancels indoor multipath inter-symbol interference (ISI) |
| **Phase & Decoding** | `Costas Loop` + `Differential Decoder` | Eliminates 90° phase lock ambiguity and decodes differential symbols |
| **Framing & Sync** | `Correlate Access Code - Tag` + `Frame Deframer` | Detects sync tag (`threshold=2`), verifies CRC-8, sends ACKs, writes `received.bin` |
| **Diagnostics** | `Freq Offset Monitor` + `QT GUI Sinks` | Tracks per-node carrier offset and visualizes TX/RX spectra and constellations |

### 4. ARQ Reliability & Group Broadcasts
- **Stop-and-Wait ARQ:** Continuous frame passes repeat until target ACKs arrive.
- **Two-Copy Chunk Voting:** Multi-chunk payloads require two identical copies per chunk to eliminate bit-error corruption.
- **12s Presence Tracking:** Group broadcasts (ID `255`) wait only for active peers heard within the last 12 seconds.
- **Random Pass Start & 60s Limit:** Random chunk starting offsets prevent repeated fade locks, capped at 15 TDMA cycles (60 s) per broadcast.

### 5. Security & Transport (`chat_app.py`)
- **Encrypt-Then-MAC Security:** Payloads are encrypted using **HMAC-SHA256 in counter mode** with a random 12-byte nonce per message, then signed with an **8-byte (64-bit) HMAC-SHA256 tag** over the 11-byte `SDRC` header + ciphertext.
- **Shared Group Key:** Configured via `~/Documents/data/key.txt` (falls back to a built-in default key if absent). A 4-character **key fingerprint** (`🔑`) is displayed in the window title and chat header.
- **Multi-Part Large File Transfer:** Files larger than one radio message (`65,025` bytes) are automatically split into up to **50 parts** (60,000 bytes/part, up to **3 MB** total) and reassembled with a live progress bar while text messages interleave between parts.

### 6. Desktop Chat Application (PyQt6)
- **Rich Media Support & Automatic Compression:**
  - **Images:** EXIF-rotated, resized (max 800 px), and JPEG-compressed to fit within ~60 KB.
  - **Voice Notes:** Recorded in-app (~7 s max) and encoded as **8 kHz mono µ-law WAV** (`ffmpeg`, no external Codec2 binary required) with high-pass/low-pass filtering, noise reduction, and dynamic normalization.
  - **Audio Clips:** Compressed to mono **Opus** (with AAC fallback), trimmed to 180 s max.
  - **Video Clips:** Transcoded to 144p H.264/AAC MP4 at 10 fps, trimmed to 30 s max.
- **Modern-Inspired UI:** Dark and Light themes, customizable chat wallpaper, per-node color-coded avatars, contact renaming, unread badges, persistent `history_<node>.jsonl` replay, and organized sent/received media folders.
- **Delivery Status Ticks:** `🕓` Queued → `✓` Picked up by radio → `✓✓` Delivered (ACKed) → `✗` Failed (double-click to resend).
- **Hardware & Node Guards:** Reads `node_identity.txt` and `tx_status.txt` to verify the GNU Radio flowgraph is running and matches the selected node.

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
- **Hardware:** 2 to 4 **ANTSDR E200 / PlutoSDR** (AD9361-based SDRs reachable from GNU Radio)
- **Python 3 Packages:** `PyQt6`, `pillow` (`pip install PyQt6 pillow`)
- **System Tools:** `ffmpeg` (for voice notes, audio, and video compression: `sudo apt install ffmpeg`)
- **Time Sync:** Working clock synchronization on every laptop (`start_node.sh` enables and waits for time sync)

## Setup & Usage

Perform these steps on each laptop:

1. Extract the release package (`zygen_1.1(final)`) into your `~/Documents` folder.
2. Move the `data` folder so it sits directly at `~/Documents/data`.
3. Open `Final.grc` (or `duplex/duplex_v15(final).grc`) in **GNU Radio Companion**.
4. Set the **Node ID** for this laptop (see table above) and verify the **File Sink** path points to `~/Documents/data/received.bin`.
5. Copy `chat_app.py` and `start_node.sh` from `data` to your home directory (or run them directly from there).
6. Optional: Create `~/Documents/data/key.txt` with a shared secret phrase (identical on all laptops) for private encrypted chats.
7. Connect the ANTSDR E200 / PlutoSDR and **start the flowgraph** in GNU Radio Companion.
8. Launch the chat application from a terminal:

   ```bash
   chmod +x start_node.sh
   ./start_node.sh
   ```

9. Select the node letter (`A`, `B`, `C`, or `D`) matching the Node ID configured in the flowgraph.

## Repository Layout

| Path | Description |
| ----- | ----- |
| `zygen_1.1/data/` | Final integrated system: `Final.grc`, `chat_app.py`, and `start_node.sh` |
| `simplex/` | One-way link prototypes and early development versions |
| `duplex/` | Two-way link and TDMA/ARQ development versions (including `duplex_v15(final).grc`) |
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
