import sys
import os
import subprocess
import io
import tempfile
import json
import math
import time
import shutil
import hmac
import hashlib

try:
    from PIL import Image, ImageOps
except ImportError:            # the app still starts; sending a picture then says what is missing
    Image = None
    ImageOps = None

from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QScrollArea, QLineEdit, QPushButton,
                             QLabel, QListWidget, QSpacerItem, QSizePolicy, QFileDialog,
                             QStackedWidget, QInputDialog, QMessageBox)
from PyQt6.QtCore import Qt, QTimer, QUrl, QRectF, QPointF, QThread, pyqtSignal, QLockFile
from PyQt6.QtGui import QFont, QPixmap, QColor, QPainter, QPainterPath, QPen, QPolygonF
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput, QMediaRecorder, QMediaCaptureSession, QAudioInput, QMediaFormat, QMediaDevices
from PyQt6.QtMultimediaWidgets import QVideoWidget

# --- 4-Node Map ---
NODE_MAP = {"A": 10, "B": 11, "C": 12, "D": 13}
ID_TO_LETTER = {10: "A", 11: "B", 12: "C", 13: "D"}

# --- Binary Envelope: 11-byte header + payload + 8-byte signature ---
MAGIC = b'SDRC'
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'}
AUDIO_EXT = {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac', '.c2'}
VIDEO_EXT = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
MAX_BLOB = 255 * 255        # largest message the framer can send: 255 chunks x 255 bytes = 65,025
MAC_LEN = 8                 # signature bytes appended to every message
RX_STALL_SECONDS = 10       # a half-received message older than this is dropped
MAX_VOICE_SECONDS = 60      # voice notes stop by themselves here
MAX_AUDIO_SECONDS = 15      # attached audio is cut here (the user is told)
MAX_VIDEO_SECONDS = 3       # attached video is cut here (the user is told)
LOAD_TIMEOUT = 20           # seconds to wait until the radio says it picked a message up
OUTBOX_TIMEOUT = 45         # seconds to wait for a delivery result before sending the next message
HISTORY_REPLAY = 200        # how many old bubbles are restored at start-up
C2_BYTES_PER_SEC = 300      # Codec2 2400 bps = 300 bytes per second of speech

AUTH_KEY = b'sdr-default-key'                                   # replaced by ~/Documents/data/key.txt
WORK_DIR = os.path.join(tempfile.gettempdir(), "sdr_chat_work")  # per-node folder, set in SmoothMessageUI

def load_auth_key(data_dir):
    try:
        with open(os.path.join(data_dir, 'key.txt'), 'rb') as f:
            key = f.read().strip()
        if key:
            return key
    except OSError:
        pass
    return b'sdr-default-key'

def make_mac(data):
    return hmac.new(AUTH_KEY, data, hashlib.sha256).digest()[:MAC_LEN]

def work_dir():
    os.makedirs(WORK_DIR, exist_ok=True)
    return WORK_DIR

def work_file(name):
    return os.path.join(work_dir(), name)

def safe_filename(name, default="file"):
    """A name that came over the air is never trusted: no folders, no hidden files, no odd characters."""
    name = name.replace('\\', '/').split('/')[-1]
    name = ''.join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*').strip().lstrip('.')
    return name[:100] or default

def fmt_ts(epoch):
    lt = time.localtime(epoch)
    if time.strftime("%Y%m%d", lt) == time.strftime("%Y%m%d"):
        return time.strftime("%H:%M", lt)
    return time.strftime("%d %b %H:%M", lt)

def pack_text(text, dest_id, src_id):
    payload = text.encode('utf-8')
    env = MAGIC + b'T' + bytes([dest_id, src_id]) + len(payload).to_bytes(4, 'big') + payload
    return env + make_mac(env)

def pack_file(path, dest_id, src_id):
    name = os.path.basename(path).encode('utf-8')[:255]
    with open(path, 'rb') as f:
        file_bytes = f.read()
    payload = bytes([len(name)]) + name + file_bytes
    env = MAGIC + b'F' + bytes([dest_id, src_id]) + len(payload).to_bytes(4, 'big') + payload
    return env + make_mac(env)


# --- SDR Media Compression Helpers ---
# Every helper returns (path, note). note is "" or a sentence telling the user what was cut.
# Every helper raises an error with a readable reason instead of quietly returning the big original.
def run_cmd(cmd, what):
    if shutil.which(cmd[0]) is None:
        raise RuntimeError(f"'{cmd[0]}' is not installed (sudo apt install ffmpeg codec2)")
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except subprocess.CalledProcessError:
        raise RuntimeError(f"{what} failed ({cmd[0]} returned an error)")

def media_duration(path):
    if shutil.which('ffprobe') is None:
        return None
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return float(out)
    except Exception:
        return None

def compress_image(input_path, max_bytes=60000):
    if Image is None:
        raise RuntimeError("Pillow is not installed (pip install pillow)")
    img = Image.open(input_path)
    img = ImageOps.exif_transpose(img)            # honour the rotation tag phones store
    if img.mode != "RGB":
        img = img.convert("RGB")
    max_dim = 800
    img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    quality = 85
    output_io = io.BytesIO()
    while True:
        output_io.seek(0)
        output_io.truncate(0)
        img.save(output_io, format='JPEG', quality=quality, optimize=True)
        size = output_io.tell()
        if size <= max_bytes or quality <= 10: break
        quality -= 10
        if quality < 30:
            max_dim = int(max_dim * 0.75)
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    out = work_file(f"image_{int(time.time() * 1000)}.jpg")
    with open(out, "wb") as f:
        f.write(output_io.getvalue())
    return out, ""

def compress_audio(input_path, max_bytes=60000):
    note = ""
    dur = media_duration(input_path)
    if dur and dur > MAX_AUDIO_SECONDS + 0.5:
        note = f"The audio is {dur:.0f} s long, only the first {MAX_AUDIO_SECONDS} s were sent."
    out = work_file(f"audio_{int(time.time() * 1000)}.m4a")
    run_cmd(['ffmpeg', '-y', '-i', input_path, '-t', str(MAX_AUDIO_SECONDS), '-ac', '1', '-ar', '16000',
             '-c:a', 'aac', '-b:a', '16k', '-fs', str(max_bytes), out], "audio compression")
    return out, note

def compress_video(input_path, max_bytes=60000):
    note = ""
    dur = media_duration(input_path)
    if dur and dur > MAX_VIDEO_SECONDS + 0.5:
        note = f"The video is {dur:.0f} s long, only the first {MAX_VIDEO_SECONDS} s were sent."
    out = work_file(f"video_{int(time.time() * 1000)}.mp4")
    run_cmd(['ffmpeg', '-y', '-i', input_path, '-t', str(MAX_VIDEO_SECONDS), '-vf', 'scale=-2:144', '-r', '10',
             '-c:v', 'libx264', '-crf', '38', '-preset', 'ultrafast',
             '-c:a', 'aac', '-b:a', '16k', '-ac', '1', '-fs', str(max_bytes), out], "video compression")
    return out, note

def compress_voice_codec2(input_path):
    """Voice note -> Codec2 2400 bps (about 300 bytes per second of speech)."""
    stamp = int(time.time() * 1000)
    tmp_raw = work_file(f"voice_{stamp}.raw")
    tmp_c2 = work_file(f"voice_{stamp}.c2")
    try:
        # 1. recording -> 8000 Hz mono RAW, max 60 s, +6 dB with a limiter so loud peaks cannot clip
        run_cmd(['ffmpeg', '-y', '-i', input_path, '-t', str(MAX_VOICE_SECONDS), '-ar', '8000', '-ac', '1',
                 '-filter:a', 'volume=2.0,alimiter=limit=0.9:level=0', '-f', 's16le', tmp_raw], "voice conversion")
        # 2. RAW -> Codec2 2400 bps
        run_cmd(['c2enc', '2400', tmp_raw, tmp_c2], "voice encoding")
    finally:
        if os.path.exists(tmp_raw):
            os.remove(tmp_raw)
    if not os.path.exists(tmp_c2) or os.path.getsize(tmp_c2) == 0:
        raise RuntimeError("Codec2 produced an empty file")
    return tmp_c2, ""


# --- Custom UI Widgets ---
class AudioPlayerWidget(QWidget):
    _playing = None          # the bubble that is playing right now (only one at a time)

    def __init__(self, filepath):
        super().__init__()
        self.filepath = filepath
        self.is_c2 = filepath.lower().endswith('.c2')
        self.prepared = False
        self.playback_file = filepath

        layout = QHBoxLayout()
        layout.setContentsMargins(5, 5, 5, 5)

        self.play_btn = QPushButton("▶")
        self.play_btn.setFixedSize(30, 30)
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.setStyleSheet("""
            QPushButton { border-radius: 15px; background: #00B4D8; color: black; font-weight: bold; }
            QPushButton:hover { background: #0077B6; color: white; }
        """)
        self.play_btn.clicked.connect(self.toggle_play)

        if self.is_c2:
            try:
                secs = max(1, round(os.path.getsize(filepath) / C2_BYTES_PER_SEC))
            except OSError:
                secs = 0
            title = f"🎤 Voice note  {secs // 60}:{secs % 60:02d}"
        else:
            title = f"🎵 {os.path.basename(filepath)}"
        self.label = QLabel(title)
        self.label.setStyleSheet("color: #E2E8F0; background: transparent; border: none; font-size: 13px;")

        layout.addWidget(self.play_btn)
        layout.addWidget(self.label)
        self.setLayout(layout)

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(1.0)  # CRITICAL: Forces Ubuntu to unmute the widget
        self.player.setAudioOutput(self.audio_output)
        self.player.playbackStateChanged.connect(self.update_btn_state)
        if not self.is_c2:
            self.player.setSource(QUrl.fromLocalFile(filepath))
            self.prepared = True

    def _prepare(self):
        """Codec2 -> WAV, done the first time the note is played (keeps start-up and history loading fast)."""
        work = tempfile.mkdtemp(prefix="dec_", dir=work_dir())     # own folder per bubble: nothing gets overwritten
        tmp_raw = os.path.join(work, "voice.raw")
        wav = os.path.join(work, "voice.wav")
        try:
            run_cmd(['c2dec', '2400', self.filepath, tmp_raw], "voice decoding")
            run_cmd(['ffmpeg', '-y', '-f', 's16le', '-ar', '8000', '-ac', '1', '-i', tmp_raw, wav], "voice conversion")
        except Exception as e:
            self.label.setText(f"⚠ Voice note could not be decoded: {e}")
            self.play_btn.setEnabled(False)
            return False
        self.playback_file = wav
        self.player.setSource(QUrl.fromLocalFile(wav))
        self.prepared = True
        return True

    def toggle_play(self):
        if not self.prepared and not self._prepare():
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            other = AudioPlayerWidget._playing
            if other is not None and other is not self:
                try:
                    other.player.pause()
                except RuntimeError:        # that bubble no longer exists
                    pass
            AudioPlayerWidget._playing = self
            self.player.play()

    def update_btn_state(self, state):
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.play_btn.setText("⏸")
        else:
            self.play_btn.setText("▶")


class VideoPlayerWidget(QWidget):
    def __init__(self, filepath):
        super().__init__()
        layout = QVBoxLayout()
        layout.setContentsMargins(5, 5, 5, 5)

        self.video_widget = QVideoWidget()
        self.video_widget.setFixedSize(250, 140)

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.player.setAudioOutput(self.audio_output)
        self.player.setVideoOutput(self.video_widget)
        self.player.setSource(QUrl.fromLocalFile(filepath))

        self.play_btn = QPushButton("▶ Play Media")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.setStyleSheet("""
            QPushButton { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #00E5FF, stop:1 #0077B6); 
            color: black; border-radius: 12px; padding: 6px; font-weight: bold; }
            QPushButton:hover { opacity: 0.8; }
        """)
        self.play_btn.clicked.connect(self.toggle_play)

        layout.addWidget(self.video_widget)
        layout.addWidget(self.play_btn)
        self.setLayout(layout)
        self.player.playbackStateChanged.connect(self.update_btn_state)

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def update_btn_state(self, state):
        self.play_btn.setText("⏸ Pause" if state == QMediaPlayer.PlaybackState.PlayingState else "▶ Play Media")

class ChatBubble(QWidget):
    def __init__(self, content_widget, is_me=True, avatar_letter="", ts=""):
        super().__init__()
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 8, 0, 8)
        
        # Profile Avatar
        avatar = QLabel(avatar_letter)
        avatar.setFixedSize(34, 34)
        avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        
        bubble_container = QWidget()
        bubble_container.setObjectName("bubble")
        bubble_layout = QVBoxLayout(bubble_container)
        bubble_layout.setContentsMargins(16, 14, 16, 14)
        bubble_layout.addWidget(content_widget)

        # footer: time and (for my own messages) the delivery status
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.addStretch(1)
        self.ts_label = QLabel(ts)
        self.status_label = QLabel("")
        for lab in (self.ts_label, self.status_label):
            lab.setStyleSheet("color: rgba(255, 255, 255, 0.45); font-size: 11px; background: transparent;")
            footer.addWidget(lab)
        bubble_layout.addLayout(footer)
        
        if is_me:
            # Outgoing Bubble Style (User)
            avatar.setStyleSheet("background: #0077B6; color: white; border-radius: 17px; font-weight: bold; font-size: 14px;")
            style = """
                QWidget#bubble { 
                    background: #005C4B;
                    border: 1px solid rgba(0, 229, 255, 0.25);
                    border-radius: 20px;
                    border-bottom-right-radius: 4px;
                }
                QLabel { color: #FFFFFF; background: transparent; font-size: 14px; }
            """
        else:
            # Incoming Bubble Style (Contact)
            avatar.setStyleSheet("background: #FF0055; color: white; border-radius: 17px; font-weight: bold; font-size: 14px;")
            style = """
                QWidget#bubble { 
                    background: #202C33; 
                    border: 1px solid rgba(255, 255, 255, 0.05);
                    border-radius: 20px;
                    border-bottom-left-radius: 4px;
                }
                QLabel { color: #CBD5E1; background: transparent; font-size: 14px; }
            """
            
        bubble_container.setStyleSheet(style)
        bubble_container.setMaximumWidth(450)
        
        spacer = QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        if is_me:
            layout.addSpacerItem(spacer)
            layout.addWidget(bubble_container)
            layout.addWidget(avatar)
        else:
            layout.addWidget(avatar)
            layout.addWidget(bubble_container)
            layout.addSpacerItem(spacer)
            
        self.setLayout(layout)



    def set_status(self, text):
        self.status_label.setText(("   " + text) if text else "")


class WallpaperFrame(QWidget):
    """Chat background: dark teal with a faint doodle pattern, like WhatsApp's default.
    Drop a picture at ~/Documents/data/wallpaper.png (or .jpg) to use your own instead."""

    BG = QColor('#0B141A')

    def __init__(self, custom_path_base=None, radius=15):
        super().__init__()
        self.radius = radius
        self.custom = None
        self.custom_scaled = None
        if custom_path_base:
            for ext in ('.png', '.jpg', '.jpeg'):
                p = custom_path_base + ext
                if os.path.exists(p):
                    pm = QPixmap(p)
                    if not pm.isNull():
                        self.custom = pm
                        break
        self.tile = self._make_tile()

    # ----- doodle drawing (all shapes fit inside about +-14 px around (0, 0)) -----
    @staticmethod
    def _bubble(p):
        path = QPainterPath()
        path.addRoundedRect(QRectF(-13, -10, 26, 18), 6, 6)
        p.drawPath(path)
        p.drawPolyline(QPolygonF([QPointF(-6, 8), QPointF(-9, 14), QPointF(0, 8)]))

    @staticmethod
    def _heart(p):
        path = QPainterPath()
        path.moveTo(0, 12)
        path.cubicTo(-18, -2, -10, -14, 0, -5)
        path.cubicTo(10, -14, 18, -2, 0, 12)
        p.drawPath(path)

    @staticmethod
    def _star(p):
        pts = []
        for i in range(10):
            r = 13 if i % 2 == 0 else 5.5
            a = -math.pi / 2 + i * math.pi / 5
            pts.append(QPointF(r * math.cos(a), r * math.sin(a)))
        p.drawPolygon(QPolygonF(pts))

    @staticmethod
    def _note(p):
        p.drawEllipse(QRectF(-10, 4, 10, 8))
        p.drawLine(QPointF(0, 8), QPointF(0, -12))
        p.drawLine(QPointF(0, -12), QPointF(9, -7))

    @staticmethod
    def _bolt(p):
        p.drawPolyline(QPolygonF([QPointF(3, -14), QPointF(-7, 2), QPointF(0, 2),
                                  QPointF(-3, 14), QPointF(8, -3), QPointF(1, -3), QPointF(3, -14)]))

    @staticmethod
    def _smile(p):
        p.drawEllipse(QRectF(-12, -12, 24, 24))
        p.drawPoint(QPointF(-4.5, -3))
        p.drawPoint(QPointF(4.5, -3))
        p.drawArc(QRectF(-7, -4, 14, 12), 200 * 16, 140 * 16)

    @staticmethod
    def _plane(p):
        p.drawPolygon(QPolygonF([QPointF(-13, -2), QPointF(13, -11), QPointF(5, 12), QPointF(0, 3)]))
        p.drawLine(QPointF(-13, -2), QPointF(0, 3))

    @staticmethod
    def _sparkle(p):
        p.drawPolygon(QPolygonF([QPointF(0, -13), QPointF(3, -3), QPointF(13, 0), QPointF(3, 3),
                                 QPointF(0, 13), QPointF(-3, 3), QPointF(-13, 0), QPointF(-3, -3)]))

    @staticmethod
    def _ring(p):
        p.drawEllipse(QRectF(-11, -11, 22, 22))
        p.drawEllipse(QRectF(-4, -4, 8, 8))

    def _make_tile(self, size=360, step=90):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(255, 255, 255, 22))
        pen.setWidthF(1.7)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        shapes = [self._bubble, self._heart, self._star, self._note, self._bolt,
                  self._smile, self._plane, self._sparkle, self._ring]
        angles = [-18, 12, 25, -30, 8, -10, 20, -24, 15, -6, 30, -14]
        n = size // step
        k = 0
        layout = [[0, 2, 5, 7], [3, 8, 1, 4], [6, 0, 3, 2], [5, 7, 8, 1]]
        for r in range(n):
            for c in range(n):
                x = c * step + (step / 2 if r % 2 else 0) + step / 2
                y = r * step + step / 2
                shape = shapes[layout[r % 4][c % 4]]
                ang = angles[k % len(angles)]
                k += 1
                # draw the 9 wrapped copies so the tile repeats without a visible seam
                for dx in (-size, 0, size):
                    for dy in (-size, 0, size):
                        p.save()
                        p.translate(x + dx, y + dy)
                        p.rotate(ang)
                        shape(p)
                        p.restore()
        p.end()
        return pm

    def resizeEvent(self, event):
        if self.custom is not None and self.width() > 0 and self.height() > 0:
            self.custom_scaled = self.custom.scaled(
                self.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation)
        super().resizeEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), self.radius, self.radius)
        p.setClipPath(clip)
        if self.custom_scaled is not None:
            x = (self.width() - self.custom_scaled.width()) // 2
            y = (self.height() - self.custom_scaled.height()) // 2
            p.drawPixmap(x, y, self.custom_scaled)
            p.fillRect(self.rect(), QColor(5, 12, 16, 150))   # darken so bubbles stay readable
        else:
            p.fillRect(self.rect(), self.BG)
            p.drawTiledPixmap(self.rect(), self.tile)
        p.end()



class Job(QThread):
    """Runs a slow function (ffmpeg, Codec2) off the UI thread so the window never freezes."""
    done = pyqtSignal(int, object, str)          # job id, result, error text

    def __init__(self, jid, fn, args):
        super().__init__()
        self.jid, self.fn, self.args = jid, fn, args

    def run(self):
        try:
            self.done.emit(self.jid, self.fn(*self.args), "")
        except Exception as e:
            self.done.emit(self.jid, None, str(e))


class SmoothMessageUI(QMainWindow):

    def load_node_names(self):
        # Default fallback names
        default_names = {
            10: "Node A",
            11: "Node B",
            12: "Node C",
            13: "Node D",
            255: "Broadcast (All Nodes)"
        }
        if os.path.exists(self.names_file):
            try:
                with open(self.names_file, 'r') as f:
                    data = json.load(f)
                    # Convert string JSON keys back to integers
                    return {int(k): v for k, v in data.items()}
            except Exception:
                pass
        return default_names

    def save_node_names(self):
        try:
            with open(self.names_file, 'w') as f:
                json.dump(self.node_names, f, indent=4)
        except Exception as e:
            print(f"Error saving names: {e}")

    def rename_contact(self, item):
        idx = self.sidebar.row(item)
        old_name, dest_id = self.contacts[idx]
        
        # Don't allow renaming the broadcast group if you prefer, or allow it
        new_name, ok = QInputDialog.getText(self, "Rename Device", f"Enter new name for {old_name}:", QLineEdit.EchoMode.Normal, old_name)
        
        if ok and new_name.strip():
            clean_name = new_name.strip()
            self.node_names[dest_id] = clean_name
            self.contacts[idx] = (clean_name, dest_id)
            self._refresh_sidebar_item(dest_id)
            self.header_label.setText(f"Chatting with: {clean_name}")
            self.save_node_names()


    def __init__(self, node_letter="A"):
        super().__init__()
        global WORK_DIR, AUTH_KEY
        self.node_letter = node_letter.upper()
        self.node_id = NODE_MAP[self.node_letter]
        
        home = os.path.expanduser('~')
        data_dir = f'{home}/Documents/data'
        os.makedirs(data_dir, exist_ok=True)

        self.names_file = f'{data_dir}/node_names.json'
        self.node_names = self.load_node_names()

        self.tx_file = f'{data_dir}/message.bin'
        self.rx_file = f'{data_dir}/received.bin'
        self.downloads_dir = f'{home}/sdr_downloads_{self.node_letter}'
        os.makedirs(self.downloads_dir, exist_ok=True)

        self.data_dir = data_dir
        self.sent_dir = f'{home}/sdr_sent_{self.node_letter}'
        os.makedirs(self.sent_dir, exist_ok=True)
        self.history_file = f'{data_dir}/history_{self.node_letter}.jsonl'
        self.status_file = f'{data_dir}/tx_status.txt'            # written by the framer
        self.identity_file = f'{data_dir}/node_identity.txt'      # written by the framer
        AUTH_KEY = load_auth_key(data_dir)
        WORK_DIR = os.path.join(tempfile.gettempdir(), f"sdr_chat_work_{self.node_letter}")
        shutil.rmtree(WORK_DIR, ignore_errors=True)               # temp files of the previous session
        os.makedirs(WORK_DIR, exist_ok=True)
            
        self.rx_read_pos = os.path.getsize(self.rx_file) if os.path.exists(self.rx_file) else 0
        self.rx_buffer = bytearray()
        self.rx_wait_since = None
        self.rx_busy = False
        self.unread = {}
        self.outbox = []
        self.busy = False
        self.flushing = False
        self._jobs = []
        self._job_callbacks = {}
        self._next_job_id = 0
        self._last_reject_note = 0.0
        self.warned_identity = None

        self.setWindowTitle(f"SDR Dark Glass - Node {self.node_letter}")
        self.resize(950, 750)
        
        # --- Deep Background Gradient ---
        central_bg = QWidget()
        central_bg.setObjectName("central_bg")
        central_bg.setStyleSheet("""
            QWidget#central_bg {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, 
                    stop:0 #050505, stop:0.4 #0A1428, stop:1 #001A24);
            }
        """)
        self.setCentralWidget(central_bg)

        main_layout = QHBoxLayout(central_bg)
        main_layout.setContentsMargins(15, 15, 15, 15) 
        main_layout.setSpacing(15)

        # --- Sidebar ---
        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(260)
        self.sidebar.setStyleSheet("""
            QListWidget { 
                background: rgba(10, 15, 25, 0.7); 
                border: 1px solid rgba(255, 255, 255, 0.05); 
                border-radius: 15px;
                outline: none; padding: 10px;
            }
            QListWidget::item { 
                padding: 18px; border-radius: 12px; color: #8A9BB4; font-size: 14px; margin-bottom: 5px;
            }
            QListWidget::item:hover { background: rgba(255, 255, 255, 0.05); }
            QListWidget::item:selected { 
                background: rgba(0, 180, 216, 0.15); 
                color: #FFFFFF; font-weight: bold;
                border-left: 4px solid #00E5FF;
            }
        """)
        
        self.contacts = [(self.node_names.get(255, "Broadcast (All Nodes)"), 255)]
        for letter, nid in NODE_MAP.items():
            if letter != self.node_letter:
                display_name = self.node_names.get(nid, f"Node {letter}")
                self.contacts.append((display_name, nid))
                
        for name, _ in self.contacts:
            self.sidebar.addItem(name)
        self.sidebar.setCurrentRow(0)
        
        # Connect double-click on sidebar items to trigger renaming
        self.sidebar.itemDoubleClicked.connect(self.rename_contact)

        # Main Chat Container
        chat_widget = QWidget()
        chat_widget.setStyleSheet("background: transparent;")
        chat_layout = QVBoxLayout(chat_widget)
        chat_layout.setContentsMargins(0, 0, 0, 0)
        chat_layout.setSpacing(15)

        # Chat Header
        self.header_label = QLabel("Chatting with: Broadcast (All Nodes)")
        self.header_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.header_label.setStyleSheet("""
            QLabel {
                background: transparent; color: #FFFFFF; font-weight: bold; font-size: 16px; 
                padding-bottom: 10px; border-bottom: 1px solid rgba(255, 255, 255, 0.08);
            }
        """)
        self.sidebar.currentRowChanged.connect(self._on_chat_changed)

        self.chat_stack = QStackedWidget()
        self.chat_layouts = {}
        self.scroll_areas = {}

        for name, dest_id in self.contacts:
            container = QWidget()
            container.setStyleSheet("background: transparent;")
            layout = QVBoxLayout(container)
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            layout.setContentsMargins(10, 10, 10, 10)
            self.chat_layouts[dest_id] = layout
            
            scroll_area = QScrollArea()
            scroll_area.setWidgetResizable(True)
            scroll_area.setStyleSheet("QScrollArea { border: none; background: transparent; }")
            scroll_area.viewport().setStyleSheet("background: transparent;")
            scroll_area.setWidget(container)
            
            self.scroll_areas[dest_id] = scroll_area
            self.chat_stack.addWidget(scroll_area)
            scroll_area.verticalScrollBar().valueChanged.connect(self.check_scroll_position)

        self.sidebar.currentRowChanged.connect(self.chat_stack.setCurrentIndex)
        
        self.sidebar.currentRowChanged.connect(lambda _: self.check_scroll_position())

        # --- New Message Notification Button (Icon Only) ---
        self.new_msg_btn = QPushButton("⬇")
        self.new_msg_btn.setFixedSize(40, 40)
        self.new_msg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_msg_btn.setStyleSheet("""
            QPushButton {
                background: rgba(0, 229, 255, 0.15);
                color: #00E5FF;
                font-size: 20px;
                font-weight: bold;
                border-radius: 20px;
                border: 1px solid rgba(0, 229, 255, 0.4);
            }
            QPushButton:hover { background: rgba(0, 229, 255, 0.3); }
        """)
        self.new_msg_btn.hide()
        self.new_msg_btn.clicked.connect(self.scroll_to_bottom)

        self.new_msg_layout = QHBoxLayout()
        self.new_msg_layout.addSpacerItem(QSpacerItem(40, 10, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))
        self.new_msg_layout.addWidget(self.new_msg_btn)
        self.new_msg_layout.setContentsMargins(0, 0, 20, 0)
        

        # --- Updated Input Area (Individual Rounded Elements) ---
        input_widget = QWidget()
        input_layout = QHBoxLayout(input_widget)
        input_layout.setContentsMargins(0, 10, 0, 0)
        input_layout.setSpacing(12)
        
        # Attachment Button (Circle)
        self.attach_btn = QPushButton("+")
        self.attach_btn.setFixedSize(45, 45)
        self.attach_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.attach_btn.setStyleSheet("""
            QPushButton { 
                background: rgba(255, 255, 255, 0.05); 
                color: #00E5FF; 
                font-size: 24px; 
                font-weight: bold;
                border-radius: 22px; 
                border: 1px solid rgba(255, 255, 255, 0.1);
            }
            QPushButton:hover { background: rgba(255, 255, 255, 0.1); }
        """)
        self.attach_btn.clicked.connect(self.send_file)
        
        # Voice Record Button (Circle)
        self.record_btn = QPushButton("🎙")
        self.record_btn.setFixedSize(45, 45)
        self.record_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.record_btn.setStyleSheet("""
            QPushButton { 
                background: rgba(255, 255, 255, 0.05); 
                color: #00E5FF; 
                font-size: 20px; 
                border-radius: 22px; 
                border: 1px solid rgba(255, 255, 255, 0.1);
            }
            QPushButton:hover { background: rgba(255, 255, 255, 0.1); }
        """)
        self.record_btn.clicked.connect(self.toggle_recording)

        # Cancel button (only visible while recording)
        self.cancel_btn = QPushButton("✖")
        self.cancel_btn.setFixedSize(45, 45)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.setStyleSheet(self._record_btn_style(False).replace("#00E5FF", "#FF7A90"))
        self.cancel_btn.clicked.connect(self.cancel_recording)
        self.cancel_btn.hide()

        # Text Input (Pill)
        self.input_field = QLineEdit()
        self.input_field.setFixedHeight(45)
        self.input_field.setPlaceholderText("Send a message.....")
        self.input_field.setStyleSheet("""
            QLineEdit { 
                background: rgba(15, 20, 25, 0.9); 
                border: 1px solid rgba(255, 255, 255, 0.1); 
                border-radius: 22px; 
                color: #FFFFFF; 
                font-size: 15px; 
                padding: 0px 20px; 
            }
            QLineEdit:focus { border: 1px solid #00E5FF; }
        """)
        self.input_field.returnPressed.connect(self.send_text)

        # Cyan Accent Button (Pill)
        self.send_btn = QPushButton("Send")
        self.send_btn.setFixedHeight(45)
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.setStyleSheet("""
            QPushButton { 
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #00E5FF, stop:1 #0077B6); 
                color: #000000; 
                font-weight: bold; 
                font-size: 14px; 
                border-radius: 22px; 
                padding: 0px 25px; 
                border: none; 
            }
            QPushButton:hover { background: #00E5FF; }
        """)
        self.send_btn.clicked.connect(self.send_text)

        input_layout.addWidget(self.attach_btn)
        input_layout.addWidget(self.record_btn)  # <--- Added
        input_layout.addWidget(self.cancel_btn)
        input_layout.addWidget(self.input_field)
        input_layout.addWidget(self.send_btn)

        chat_layout.addWidget(self.header_label)
        # WhatsApp-style wallpaper behind the messages
        # (save your own picture as wallpaper.png or wallpaper.jpg in the data folder to replace the doodles)
        self.wallpaper = WallpaperFrame(os.path.join(data_dir, 'wallpaper'))
        wp_layout = QVBoxLayout(self.wallpaper)
        wp_layout.setContentsMargins(0, 0, 0, 0)
        wp_layout.addWidget(self.chat_stack)
        chat_layout.addWidget(self.wallpaper)
        chat_layout.addLayout(self.new_msg_layout)
        chat_layout.addWidget(input_widget)

        main_layout.addWidget(self.sidebar)
        main_layout.addWidget(chat_widget)

        self._load_history()
        self._push_text(f"UI Ready. Assigned Node {self.node_letter}.", is_me=False, target_id=255, avatar_letter="SYS")


        # --- Voice Recording Setup ---
        self.capture_session = QMediaCaptureSession(self)
        self.recorder = QMediaRecorder(self)
        self.capture_session.setRecorder(self.recorder)

        # Record plain WAV when this Qt build can write it: every backend supports it and ffmpeg reads it reliably.
        self.rec_ext = ".m4a"
        rec_fmt = QMediaFormat()
        if QMediaFormat.FileFormat.Wave in rec_fmt.supportedFileFormats(QMediaFormat.ConversionMode.Encode):
            rec_fmt.setFileFormat(QMediaFormat.FileFormat.Wave)
            rec_fmt.setAudioCodec(QMediaFormat.AudioCodec.Wave)
            self.recorder.setMediaFormat(rec_fmt)
            self.rec_ext = ".wav"
        self.recorder.setQuality(QMediaRecorder.Quality.NormalQuality)

        self.audio_input = None  # Created dynamically to prevent mic locking
        self.is_recording = False
        self.current_audio_file = ""
        self.voice_dest = 255
        self.stop_polls = 0
        self.stop_timer = QTimer(self)      # polls until Qt has finished writing the file
        self.stop_timer.timeout.connect(self._check_recorder_stopped)
        self.discard_recording = False
        self.rec_started = 0.0
        self.rec_ticker = QTimer(self)      # shows the recording time and stops at the limit
        self.rec_ticker.timeout.connect(self._tick_recording)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_incoming_messages)
        self.timer.start(500)

        self.outbox_timer = QTimer(self)    # feeds message.bin one message at a time and reads delivery status
        self.outbox_timer.timeout.connect(self._pump_outbox)
        self.outbox_timer.start(300)

        self.identity_timer = QTimer(self)  # warns when the running flowgraph belongs to another node
        self.identity_timer.timeout.connect(self._check_identity)
        self.identity_timer.start(5000)

    def _get_selected_dest(self):
        idx = self.sidebar.currentRow()
        return self.contacts[idx][1]
        
        
    def check_scroll_position(self):
        dest_id = self._get_selected_dest()
        if dest_id not in self.scroll_areas: return
        sb = self.scroll_areas[dest_id].verticalScrollBar()
        # Hide the button if the user scrolls within 25px of the bottom
        if sb.value() >= sb.maximum() - 25:
            self.new_msg_btn.hide()

    def scroll_to_bottom(self):
        dest_id = self._get_selected_dest()
        if dest_id in self.scroll_areas:
            sb = self.scroll_areas[dest_id].verticalScrollBar()
            sb.setValue(sb.maximum())
        self.new_msg_btn.hide()
    
        

    def _push_widget(self, widget, is_me, target_id=None, avatar_letter="", ts=None):
        if target_id is None:
            target_id = self._get_selected_dest()
        if target_id not in self.chat_layouts:
            target_id = 255

        if not avatar_letter:
            avatar_letter = self.node_letter if is_me else "U"

        # Check if user is currently at the bottom BEFORE adding the new message
        sb = self.scroll_areas[target_id].verticalScrollBar()
        is_at_bottom = (sb.value() >= sb.maximum() - 25) or (sb.maximum() == 0)

        bubble = ChatBubble(widget, is_me, avatar_letter, fmt_ts(ts if ts else time.time()))
        self.chat_layouts[target_id].addWidget(bubble)

        # The scroll position can only be calculated after the layout has grown, so wait a moment.
        def update_scroll():
            if is_me or is_at_bottom:
                sb.setValue(sb.maximum())
                if target_id == self._get_selected_dest():
                    self.new_msg_btn.hide()
            elif target_id == self._get_selected_dest():
                # Otherwise, show the notification icon to the user
                self.new_msg_btn.show()

        QTimer.singleShot(30, update_scroll)
        return bubble

    def _push_text(self, text, is_me, target_id=None, avatar_letter="", ts=None):
        label = QLabel(text)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)   # text can be copied
        return self._push_widget(label, is_me, target_id, avatar_letter, ts)

    def _push_image(self, path, is_me, target_id=None, avatar_letter="", ts=None):
        pix = QPixmap(path)
        if pix.isNull():
            return self._push_text(f"🖼 {os.path.basename(path)} (the picture could not be opened)",
                                   is_me, target_id, avatar_letter, ts)
        label = QLabel()
        label.setPixmap(pix.scaledToWidth(min(300, pix.width()), Qt.TransformationMode.SmoothTransformation))
        label.setStyleSheet("border-radius: 12px;")
        return self._push_widget(label, is_me, target_id, avatar_letter, ts)

    def _push_audio(self, path, is_me, target_id=None, avatar_letter="", ts=None):
        return self._push_widget(AudioPlayerWidget(path), is_me, target_id, avatar_letter, ts)

    def _push_video(self, path, is_me, target_id=None, avatar_letter="", ts=None):
        return self._push_widget(VideoPlayerWidget(path), is_me, target_id, avatar_letter, ts)

    def _show_item(self, kind, value, is_me, chat, sender, ts=None):
        if kind == 'text':
            return self._push_text(value, is_me, chat, sender, ts)
        if kind == 'image':
            return self._push_image(value, is_me, chat, sender, ts)
        if kind == 'audio':
            return self._push_audio(value, is_me, chat, sender, ts)
        if kind == 'video':
            return self._push_video(value, is_me, chat, sender, ts)
        return self._push_text(f"📄 File: {os.path.basename(value)}", is_me, chat, sender, ts)

    def _error_in(self, dest_id, text):
        self._push_text(text, is_me=False, target_id=dest_id, avatar_letter="!")

    # ---------- unread markers in the sidebar ----------
    def _on_chat_changed(self, row):
        if 0 <= row < len(self.contacts):
            name, dest_id = self.contacts[row]
            self.header_label.setText(f"Chatting with: {name}")
            if self.unread.pop(dest_id, 0):
                self._refresh_sidebar_item(dest_id)

    def _refresh_sidebar_item(self, dest_id):
        for i, (name, did) in enumerate(self.contacts):
            if did == dest_id:
                n = self.unread.get(dest_id, 0)
                item = self.sidebar.item(i)
                item.setText(f"{name}    ● {n}" if n else name)
                font = item.font()
                font.setBold(n > 0)
                item.setFont(font)
                return

    def _mark_unread(self, dest_id):
        self.unread[dest_id] = self.unread.get(dest_id, 0) + 1
        self._refresh_sidebar_item(dest_id)

    # ---------- chat history (survives closing the app) ----------
    def _log_history(self, chat, is_me, kind, value, sender):
        try:
            with open(self.history_file, 'a', encoding='utf-8') as f:
                f.write(json.dumps({'t': time.time(), 'chat': chat, 'me': bool(is_me), 'kind': kind,
                                    'value': value, 'who': sender}, ensure_ascii=False) + '\n')
        except OSError:
            pass

    def _load_history(self):
        entries = []
        try:
            with open(self.history_file, encoding='utf-8') as f:
                for line in f:
                    try:
                        entries.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            return
        for e in entries[-HISTORY_REPLAY:]:
            try:
                chat = e['chat'] if e['chat'] in self.chat_layouts else 255
                kind, value = e['kind'], e['value']
                if kind in ('image', 'audio', 'video') and not os.path.exists(value):
                    self._push_text(f"📎 {os.path.basename(value)} (file no longer available)",
                                    e['me'], chat, e.get('who', ''), e['t'])
                else:
                    self._show_item(kind, value, e['me'], chat, e.get('who', ''), e['t'])
            except Exception:
                continue

    # ---------- sending ----------
    def _check_size(self, blob):
        if len(blob) > MAX_BLOB:
            raise ValueError(f"{len(blob)} bytes is over the {MAX_BLOB}-byte limit of one radio message")

    def _write_tx(self, blob):
        self._check_size(blob)
        tmp = self.tx_file + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(blob)
        os.replace(tmp, self.tx_file)

    def _keep_sent_copy(self, path):
        """Temp files are deleted at the next start, so sent media is copied somewhere permanent."""
        try:
            dst = os.path.join(self.sent_dir, os.path.basename(path))
            if os.path.abspath(dst) == os.path.abspath(path):
                return path
            base, ext = os.path.splitext(dst)
            n = 1
            while os.path.exists(dst):
                dst = f"{base}_{n}{ext}"
                n += 1
            shutil.copy2(path, dst)
            return dst
        except OSError:
            return path

    def _queue_outgoing(self, blob, dest_id, bubble):
        bubble.set_status("queued" if self.outbox else "")
        self.outbox.append({'blob': blob, 'dest': dest_id, 'bubble': bubble,
                            'state': 'queued', 'token': 0, 'since': 0.0, 'seen': False})
        self._pump_outbox()

    def _read_status(self):
        """(state, seq, token) from the framer's status file, or None."""
        try:
            with open(self.status_file) as f:
                parts = f.read().split()
            return parts[0], int(parts[1]), int(parts[2])
        except Exception:
            return None

    def _pump_outbox(self):
        """message.bin holds ONE message, so the next one is only written when the radio is done with this one."""
        if not self.outbox:
            return
        cur = self.outbox[0]
        now = time.time()
        if cur['state'] == 'queued':
            try:
                self._write_tx(cur['blob'])
                cur['token'] = os.stat(self.tx_file).st_mtime_ns
            except Exception as e:
                cur['bubble'].set_status("✗ not sent")
                self.outbox.pop(0)
                self._error_in(cur['dest'], f"System Error: {e}")
                return self._pump_outbox()
            cur['state'] = 'sending'
            cur['since'] = now
            cur['bubble'].set_status("sending…")
            return

        status = self._read_status()
        if status and status[2] == cur['token']:
            cur['seen'] = True
            if status[0] in ('DELIVERED', 'FAILED'):
                cur['bubble'].set_status("✓✓ delivered" if status[0] == 'DELIVERED' else "✗ not delivered")
                self.outbox.pop(0)
                return self._pump_outbox()
        waited = now - cur['since']
        if not cur['seen'] and waited > LOAD_TIMEOUT:
            cur['bubble'].set_status("✓ sent (no radio status)")
            self.outbox.pop(0)
            return self._pump_outbox()
        if waited > OUTBOX_TIMEOUT:
            cur['bubble'].set_status("✗ no confirmation")
            self.outbox.pop(0)
            self._pump_outbox()

    def _send_media(self, path, dest_id, note=""):
        ext = os.path.splitext(path)[1].lower()
        try:
            blob = pack_file(path, dest_id, self.node_id)
            self._check_size(blob)
        except Exception as e:
            self._error_in(dest_id, f"System Error: {e}")
            return
        kept = self._keep_sent_copy(path)
        kind = ('image' if ext in IMAGE_EXT else 'audio' if ext in AUDIO_EXT
                else 'video' if ext in VIDEO_EXT else 'file')
        bubble = self._show_item(kind, kept, True, dest_id, self.node_letter)
        self._log_history(dest_id, True, kind, kept, self.node_letter)
        if note:
            self._error_in(dest_id, "ℹ " + note)
        if bubble is not None:
            self._queue_outgoing(blob, dest_id, bubble)

    def send_text(self):
        text = self.input_field.text().strip()
        if not text: return
        dest_id = self._get_selected_dest()
        try:
            blob = pack_text(text, dest_id, self.node_id)
            self._check_size(blob)
        except Exception as e:
            self._error_in(dest_id, f"System Error: {e}")
            return
        bubble = self._push_text(text, is_me=True, target_id=dest_id, avatar_letter=self.node_letter)
        self._log_history(dest_id, True, 'text', text, self.node_letter)
        self.input_field.clear()
        self._queue_outgoing(blob, dest_id, bubble)

    def send_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select File")
        if not path: return
        dest_id = self._get_selected_dest()
        ext = os.path.splitext(path)[1].lower()
        fn = (compress_image if ext in IMAGE_EXT else compress_audio if ext in AUDIO_EXT
              else compress_video if ext in VIDEO_EXT else None)
        if fn is None:
            self._send_media(path, dest_id)             # other files go as they are (size is checked)
            return
        self._set_busy(True, "Compressing...")
        self._run_job(fn, (path,), lambda res, err: self._file_ready(res, err, dest_id))

    def _file_ready(self, res, err, dest_id):
        self._set_busy(False)
        if err:
            self._error_in(dest_id, f"System Error: {err}")
        else:
            self._send_media(res[0], dest_id, res[1])

    # ---------- background jobs ----------
    def _run_job(self, fn, args, callback):
        self._jobs = [j for j in self._jobs if not j.isFinished()]
        self._next_job_id += 1
        jid = self._next_job_id
        job = Job(jid, fn, args)
        self._job_callbacks[jid] = callback
        job.done.connect(self._job_finished)
        self._jobs.append(job)
        job.start()

    def _job_finished(self, jid, result, err):
        cb = self._job_callbacks.pop(jid, None)
        if cb:
            cb(result, err)

    def _update_buttons(self):
        self.attach_btn.setEnabled(not self.busy)
        self.record_btn.setEnabled(not self.busy and not self.flushing)

    def _set_busy(self, busy, text=""):
        self.busy = busy
        self._update_buttons()
        if not self.is_recording:
            self.input_field.setPlaceholderText(text if busy else "Send a message.....")

    # ---------- voice notes ----------
    def _record_btn_style(self, recording):
        if recording:
            return """
                QPushButton {
                    background: rgba(255, 0, 85, 0.2);
                    color: #FF0055;
                    font-size: 20px;
                    border-radius: 22px;
                    border: 1px solid rgba(255, 0, 85, 0.5);
                }
            """
        return """
                QPushButton {
                    background: rgba(255, 255, 255, 0.05);
                    color: #00E5FF;
                    font-size: 20px;
                    border-radius: 22px;
                    border: 1px solid rgba(255, 255, 255, 0.1);
                }
                QPushButton:hover { background: rgba(255, 255, 255, 0.1); }
            """

    def _reset_record_ui(self):
        self.record_btn.setText("🎙")
        self.record_btn.setStyleSheet(self._record_btn_style(False))
        self.cancel_btn.hide()
        self.input_field.setPlaceholderText("Send a message.....")
        self.input_field.setEnabled(True)

    def _voice_error(self, text):
        self._error_in(self.voice_dest, text)

    def _release_mic(self):
        # disconnect the microphone so the system-tray mic icon disappears
        self.capture_session.setAudioInput(None)
        if self.audio_input:
            self.audio_input.deleteLater()
            self.audio_input = None

    def _pick_mic(self):
        """The system default input, unless ~/Documents/data/mic.txt names another one (part of its name is enough)."""
        wanted = ""
        try:
            with open(f'{self.data_dir}/mic.txt') as f:
                wanted = f.read().strip().lower()
        except OSError:
            pass
        if wanted:
            for dev in QMediaDevices.audioInputs():
                if wanted in dev.description().lower():
                    return dev
        return QMediaDevices.defaultAudioInput()

    def toggle_recording(self):
        if not self.is_recording:
            if not QMediaDevices.audioInputs():
                self._error_in(self._get_selected_dest(), "No microphone found. Check Ubuntu Settings > Sound > Input.")
                return
            self.voice_dest = self._get_selected_dest()       # the note goes to the chat it was recorded in

            # 1. Dynamically connect the microphone so it doesn't get stuck
            self.audio_input = QAudioInput(self._pick_mic(), self)
            self.audio_input.setVolume(1.0)
            self.capture_session.setAudioInput(self.audio_input)

            # 2. Start Recording (unique file name every time)
            self.current_audio_file = work_file(f"rec_{self.node_letter}_{int(time.time() * 1000)}{self.rec_ext}")
            self.recorder.setOutputLocation(QUrl.fromLocalFile(self.current_audio_file))
            self.recorder.record()
            self.is_recording = True
            self.discard_recording = False
            self.rec_started = time.time()
            self.rec_ticker.start(500)
            QTimer.singleShot(500, self._check_start_error)

            # UI Feedback
            self.record_btn.setText("⏹")
            self.record_btn.setStyleSheet(self._record_btn_style(True))
            self.cancel_btn.show()
            self.input_field.setEnabled(False)
            self._tick_recording()
        else:
            self._stop_recording(discard=False)

    def cancel_recording(self):
        if self.is_recording:
            self._stop_recording(discard=True)

    def _stop_recording(self, discard):
        # stop() is asynchronous: the file is only complete once the recorder reports Stopped
        self.rec_ticker.stop()
        self.discard_recording = discard
        self.recorder.stop()
        self.is_recording = False
        self._reset_record_ui()
        self.flushing = True
        self._update_buttons()
        self.stop_polls = 0
        self.stop_timer.start(100)

    def _recording_finished(self):
        self.flushing = False
        self._update_buttons()

    def _tick_recording(self):
        secs = int(time.time() - self.rec_started)
        self.input_field.setPlaceholderText(f"Recording... {secs // 60}:{secs % 60:02d}    (⏹ send   ✖ cancel)")
        if self.is_recording and secs >= MAX_VOICE_SECONDS:
            self._voice_error(f"ℹ The voice note reached the {MAX_VOICE_SECONDS} s limit and was sent.")
            self._stop_recording(discard=False)

    def _check_start_error(self):
        if self.is_recording and self.recorder.error() != QMediaRecorder.Error.NoError:
            self.is_recording = False
            self.rec_ticker.stop()
            self._release_mic()
            self._reset_record_ui()
            self._voice_error(f"Recording could not start: {self.recorder.errorString()}")

    def _check_recorder_stopped(self):
        self.stop_polls += 1
        if self.recorder.error() != QMediaRecorder.Error.NoError:
            self.stop_timer.stop()
            self._release_mic()
            self._recording_finished()
            self._voice_error(f"Recording error: {self.recorder.errorString()}")
            return
        if self.recorder.recorderState() != QMediaRecorder.RecorderState.StoppedState and self.stop_polls < 50:
            return                                             # still writing (waits up to 5 s)
        self.stop_timer.stop()
        self._release_mic()
        self._recording_finished()
        if self.discard_recording:                             # the user pressed cancel
            self.discard_recording = False
            try:
                os.remove(self.recorder.actualLocation().toLocalFile() or self.current_audio_file)
            except OSError:
                pass
            return
        self.send_recorded_voice()

    def send_recorded_voice(self):
        path = self.recorder.actualLocation().toLocalFile() or self.current_audio_file
        if not os.path.exists(path) or os.path.getsize(path) < 1000:
            self._voice_error("Voice recording failed: no audio was captured (too short, or the microphone is muted).")
            return
        dest_id = self.voice_dest
        self._set_busy(True, "Encoding voice note...")
        self._run_job(compress_voice_codec2, (path,), lambda res, err: self._voice_ready(res, err, dest_id))

    def _voice_ready(self, res, err, dest_id):
        self._set_busy(False)
        if err:
            self._error_in(dest_id, f"Voice Send Error: {err}")
        else:
            self._send_media(res[0], dest_id, res[1])

    # ---------- receiving ----------
    def check_incoming_messages(self):
        if self.rx_busy or not os.path.exists(self.rx_file):
            return
        self.rx_busy = True
        try:
            current_size = os.path.getsize(self.rx_file)
            if current_size < self.rx_read_pos:
                self.rx_read_pos = 0
            if current_size > self.rx_read_pos:
                with open(self.rx_file, 'rb') as f:
                    f.seek(self.rx_read_pos)
                    new_data = f.read()
                self.rx_read_pos = current_size
                self.rx_buffer.extend(new_data)
                self.process_rx_buffer()
        finally:
            self.rx_busy = False

    def process_rx_buffer(self):
        buf = self.rx_buffer
        while True:
            i = buf.find(MAGIC)
            if i == -1:
                keep = 0
                for k in range(len(MAGIC) - 1, 0, -1):        # keep a half marker at the end for the next read
                    if buf.endswith(MAGIC[:k]):
                        keep = k
                        break
                del buf[:len(buf) - keep]
                self.rx_wait_since = None
                break
            del buf[:i]

            complete = False
            if len(buf) >= 11:
                payload_len = int.from_bytes(buf[7:11], 'big')
                if payload_len > MAX_BLOB:                     # impossible length: false marker or damaged header
                    del buf[:len(MAGIC)]
                    continue
                total_len = 11 + payload_len + MAC_LEN
                complete = len(buf) >= total_len
            if not complete:
                now = time.time()
                if self.rx_wait_since is None:
                    self.rx_wait_since = now
                elif now - self.rx_wait_since > RX_STALL_SECONDS:   # the rest never came: skip this header
                    del buf[:len(MAGIC)]
                    self.rx_wait_since = None
                    continue
                break
            self.rx_wait_since = None

            body = bytes(buf[:11 + payload_len])
            mac = bytes(buf[11 + payload_len:total_len])
            del buf[:total_len]
            if not hmac.compare_digest(mac, make_mac(body)):
                self._note_rejected()
                continue
            try:
                self._handle_message(body)
            except Exception as e:
                self._error_in(255, f"Could not open a received message: {e}")

    def _note_rejected(self):
        now = time.time()
        if now - self._last_reject_note > 10:
            self._last_reject_note = now
            self._error_in(255, "A message was ignored because its signature is wrong "
                                "(different key.txt, an older app version, or a faked sender).")

    def _handle_message(self, body):
        kind = body[4:5]
        dest_id = body[5]
        src_id = body[6]
        payload = body[11:]
        target_chat_id = 255 if dest_id == 255 else src_id
        if target_chat_id not in self.chat_layouts:
            target_chat_id = 255
        sender_letter = ID_TO_LETTER.get(src_id, str(src_id))

        if kind == b'T':
            text = payload.decode('utf-8', errors='replace')
            self._push_text(text, False, target_chat_id, sender_letter)
            self._log_history(target_chat_id, False, 'text', text, sender_letter)
        elif kind == b'F':
            if not payload:
                raise ValueError("empty file message")
            nl = payload[0]
            name = safe_filename(payload[1:1 + nl].decode('utf-8', errors='replace'))
            data = payload[1 + nl:]
            base, ext = os.path.splitext(os.path.join(self.downloads_dir, name))
            dest = base + ext
            n = 1
            while os.path.exists(dest):
                dest = f"{base}_{n}{ext}"
                n += 1
            if os.path.dirname(os.path.realpath(dest)) != os.path.realpath(self.downloads_dir):
                raise ValueError("unsafe file name rejected")
            with open(dest, 'wb') as f:
                f.write(data)
            ek = ext.lower()
            kind_name = ('image' if ek in IMAGE_EXT else 'audio' if ek in AUDIO_EXT
                         else 'video' if ek in VIDEO_EXT else 'file')
            self._show_item(kind_name, dest, False, target_chat_id, sender_letter)
            self._log_history(target_chat_id, False, kind_name, dest, sender_letter)
        else:
            return
        if target_chat_id != self._get_selected_dest():
            self._mark_unread(target_chat_id)

    # ---------- wrong-node warning ----------
    def _check_identity(self):
        """The framer writes node_identity.txt: 'node_id slot pid'. Warn when it is not this app's node."""
        try:
            with open(self.identity_file) as f:
                node_id, slot, pid = (int(x) for x in f.read().split()[:3])
        except Exception:
            return
        if not os.path.exists(f"/proc/{pid}"):          # that flowgraph is not running any more
            return
        if node_id != self.node_id and self.warned_identity != node_id:
            self.warned_identity = node_id
            self._error_in(255, f"⚠ Wrong node: this app is Node {self.node_letter} (ID {self.node_id}) but the "
                                f"running flowgraph is ID {node_id}. Fix one of them before sending.")

    def closeEvent(self, event):
        try:
            if self.is_recording:
                self.recorder.stop()
            self._release_mic()
        except Exception:
            pass
        for j in self._jobs:
            j.wait(3000)
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setFont(QFont("Ubuntu", 10))

    nodes = ["A", "B", "C", "D"]
    cfg_dir = os.path.expanduser('~/Documents/data')
    os.makedirs(cfg_dir, exist_ok=True)
    last_file = os.path.join(cfg_dir, 'last_node.txt')

    # python3 chat_app.py B   -> starts as node B without asking (start_node.sh passes it on)
    node_letter = sys.argv[1].upper() if len(sys.argv) > 1 and sys.argv[1].upper() in nodes else None
    if node_letter is None:
        try:
            with open(last_file) as f:
                last = f.read().strip().upper()
        except OSError:
            last = "A"
        node_letter, ok = QInputDialog.getItem(None, "SDR Node Selection", "Select this device's Node Identity:",
                                               nodes, current=nodes.index(last) if last in nodes else 0, editable=False)
        if not ok or not node_letter: sys.exit(0)
    try:
        with open(last_file, 'w') as f:
            f.write(node_letter)
    except OSError:
        pass

    # one app per node on this computer
    lock = QLockFile(os.path.join(tempfile.gettempdir(), f"sdr_chat_node_{node_letter}.lock"))
    if not lock.tryLock(200):
        QMessageBox.warning(None, "Already running", f"Node {node_letter} is already running on this computer.")
        sys.exit(1)

    window = SmoothMessageUI(node_letter=node_letter)
    window._lock = lock
    window.show()
    sys.exit(app.exec())
