# Zygen: a 4-node SDR chat network

Two to four laptops, each with an ANTSDR E200, talk to each other over the air.
The radio side is a GNU Radio QPSK link with its own framing, CRC and acknowledgements.
On top of it runs a small desktop chat app that sends text, pictures, audio, video and voice notes.

> University project: EN2130 Communication Design Project. 

## What it does

- Differential QPSK over the air on 432 MHz (2 Msps, 4 samples per symbol; the exact values are in `Final.grc`)
- Four nodes share one frequency by taking turns (TDMA, 4 slots of 1 s). Every laptop must have a synchronised clock
- Own data link layer: frame header with addressing, sequence numbers, CRC-8, chunking of long messages, ACK based delivery, duplicate removal
- Unicast to one node or broadcast to everyone, up to 65,025 bytes per message
- Chat app (PyQt6): text, pictures, audio, video and voice notes. Media is compressed to fit the link (pictures to about 60 KB JPEG, voice notes with Codec2)

## Node IDs

| Node ID | Device name |
|---------|-------------|
| 10      | A           |
| 11      | B           |
| 12      | C           |
| 13      | D           |

## Requirements

- Ubuntu with GNU Radio 3.10.x and the gr-iio blocks (developed on 3.10.9.2)
- 2, 3 or 4 ANTSDR E200 (or other AD9361 based radios reachable from GNU Radio)
- Python 3 with `PyQt6` and `pillow` (`pip install PyQt6 pillow`)
- `ffmpeg` and `codec2` for compression and voice notes (`sudo apt install ffmpeg codec2`)
- Working time sync on every laptop (`start_node.sh` switches it on and waits for it)

## Setup

Do this on every laptop.

1. Extract `zygen_1.1(final)` into your Documents folder, for example `/home/username/Documents`.
2. Cut the `data` folder inside it and paste it into the same Documents folder, so you have `/home/username/Documents/data`.
3. Open `Final.grc` in GNU Radio Companion.
4. Set the node ID of this laptop (table above) and change the path of the File Sink to `/home/username/Documents/data/received.bin`.
5. Find `chat_app.py` and `start_node.sh` inside `data` and copy them to your home folder.
6. Connect the ANTSDR and run the flowgraph (works with 2, 3 or 4 devices).
7. In a terminal in the home folder:
   ```bash
   chmod +x start_node.sh
   ./start_node.sh
   ```
8. Pick the device name that matches the node ID you used in the flowgraph. The chat app opens.

## Repository layout

Edit this list so it matches what is really in each folder.

| Folder | Content |
|--------|---------|
| `zygen_1.1/` | The final system: `data/` with `chat_app.py` , `start_node.sh` and `Final.grc`|
| `simplex/`   | One-way link, the first working and development versions |
| `duplex/`    | Two-way link development versions|
| `simulation/`| Loopback simulations without radios |
| `chatapp/`   | Development versions of the chat app |
| `samples/`   | Test pictures, audio and video |

Older packages (`zygen_1.0`, `zygen_1.1(final)`) are attached to the GitHub Releases page as zip files.

## Troubleshooting

- **Some nodes cannot hear each other:** the node ID in the flowgraph must match the letter you pick in the chat app, and every node needs its own ID. Make sure the clocks are synchronised, because the TDMA slots depend on them.
- **Voice notes or video do not work:** check that `ffmpeg`, `c2enc` and `c2dec` are installed.
- **Messages never arrive:** check the File Sink path (`received.bin`) and that the flowgraph is running before the chat app starts.


