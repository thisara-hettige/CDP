import sys
import os
import subprocess
import io
import tempfile
import json
import math
import time
import shutil
from PIL import Image

from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QScrollArea, QLineEdit, QPushButton,
                             QLabel, QListWidget, QSpacerItem, QSizePolicy, QFileDialog,
                             QStackedWidget, QInputDialog, QGraphicsDropShadowEffect, QFrame)
from PyQt6.QtCore import Qt, QTimer, QUrl, QRectF, QPointF
from PyQt6.QtGui import QFont, QPixmap, QColor, QPainter, QPainterPath, QPen, QPolygonF
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput, QMediaRecorder, QMediaCaptureSession, QAudioInput, QMediaFormat, QMediaDevices
from PyQt6.QtMultimediaWidgets import QVideoWidget

# --- 4-Node Map ---
NODE_MAP = {"A": 10, "B": 11, "C": 12, "D": 13}
ID_TO_LETTER = {10: "A", 11: "B", 12: "C", 13: "D"}

# --- Binary Envelope Protocol (11 Bytes Header) ---
MAGIC = b'SDRC'
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'}
AUDIO_EXT = {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac', '.c2'}
VIDEO_EXT = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
MAX_BLOB = 255 * 255   # largest message the framer can send: 255 chunks x 255 bytes = 65,025

def pack_text(text, dest_id, src_id):
    payload = text.encode('utf-8')
    return MAGIC + b'T' + bytes([dest_id, src_id]) + len(payload).to_bytes(4, 'big') + payload

def pack_file(path, dest_id, src_id):
    name = os.path.basename(path).encode('utf-8')[:255]
    with open(path, 'rb') as f:
        file_bytes = f.read()
    payload = bytes([len(name)]) + name + file_bytes
    return MAGIC + b'F' + bytes([dest_id, src_id]) + len(payload).to_bytes(4, 'big') + payload

# --- SDR Media Compression Helpers ---
def compress_image(input_path, max_bytes=60000):
    img = Image.open(input_path)
    if img.mode in ("RGBA", "P"): 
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
    tmp_path = os.path.join(tempfile.gettempdir(), "sdr_compressed_img.jpg")
    with open(tmp_path, "wb") as f:
        f.write(output_io.getvalue())
    return tmp_path

def compress_audio(input_path, max_bytes=60000):
    tmp_path = os.path.join(tempfile.gettempdir(), "sdr_compressed_aud.m4a")
    if os.path.exists(tmp_path): os.remove(tmp_path)
    cmd = ['ffmpeg', '-y', '-i', input_path, '-t', '15', '-ac', '1', '-ar', '16000',
           '-c:a', 'aac', '-b:a', '16k', '-fs', str(max_bytes), tmp_path]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return tmp_path
    except Exception: return input_path

def compress_video(input_path, max_bytes=60000):
    tmp_path = os.path.join(tempfile.gettempdir(), "sdr_compressed_vid.mp4")
    if os.path.exists(tmp_path): os.remove(tmp_path)
    cmd = ['ffmpeg', '-y', '-i', input_path, '-t', '3', '-vf', 'scale=-2:144', '-r', '10',
           '-c:v', 'libx264', '-crf', '38', '-preset', 'ultrafast',
           '-c:a', 'aac', '-b:a', '16k', '-ac', '1', '-fs', str(max_bytes), tmp_path]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return tmp_path
    except Exception: return input_path
    
    
def compress_voice_codec2(input_path):
    """Voice note -> Codec2 2400 bps (about 300 bytes per second of speech).
    Raises an error with a readable reason instead of silently sending the big original."""
    for tool in ('ffmpeg', 'c2enc'):
        if shutil.which(tool) is None:
            raise RuntimeError(f"'{tool}' is not installed (sudo apt install ffmpeg codec2)")

    stamp = int(time.time() * 1000)                       # unique names: old bubbles keep their audio
    tmp_raw = os.path.join(tempfile.gettempdir(), f"sdr_voice_{stamp}.raw")
    tmp_c2 = os.path.join(tempfile.gettempdir(), f"voice_{stamp}.c2")
    try:
        # 1. recording -> 8000 Hz, mono, RAW, max 60 s, AND digitally boost volume by 300%
        subprocess.run(['ffmpeg', '-y', '-i', input_path, '-t', '60', '-ar', '8000', '-ac', '1',
                        '-filter:a', 'volume=2.0', 
                        '-f', 's16le', tmp_raw],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        # 2. RAW -> Codec2 2400 bps
        subprocess.run(['c2enc', '2400', tmp_raw, tmp_c2],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except subprocess.CalledProcessError:
        raise RuntimeError("voice encoding failed (ffmpeg or c2enc returned an error)")
    finally:
        if os.path.exists(tmp_raw):
            os.remove(tmp_raw)

    if not os.path.exists(tmp_c2) or os.path.getsize(tmp_c2) == 0:
        raise RuntimeError("Codec2 produced an empty file")
    return tmp_c2

# --- Custom UI Widgets ---
class AudioPlayerWidget(QWidget):
    def __init__(self, filepath):
        super().__init__()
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

        self.label = QLabel(f"🎵 {os.path.basename(filepath)}")
        self.label.setStyleSheet("color: #E2E8F0; background: transparent; border: none; font-size: 13px;")

        layout.addWidget(self.play_btn)
        layout.addWidget(self.label)
        self.setLayout(layout)

                # --- CODEC2 DECODING LOGIC ---
        self.playback_file = filepath
        decode_ok = True
        if filepath.lower().endswith('.c2'):
            work = tempfile.mkdtemp(prefix="sdr_dec_")        # own folder per bubble: nothing gets overwritten
            tmp_raw = os.path.join(work, "voice.raw")
            self.playback_file = os.path.join(work, "voice.wav")
            try:
                if shutil.which('c2dec') is None or shutil.which('ffmpeg') is None:
                    raise RuntimeError("c2dec / ffmpeg missing")
                # 1. Decode ultra-low bitrate Codec2 back to RAW
                subprocess.run(['c2dec', '2400', filepath, tmp_raw],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                # 2. Re-attach WAV headers so PyQt6 can play it
                subprocess.run(['ffmpeg', '-y', '-f', 's16le', '-ar', '8000', '-ac', '1', '-i', tmp_raw, self.playback_file],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            except Exception:
                decode_ok = False
                self.label.setText("⚠ Voice note could not be decoded (sudo apt install ffmpeg codec2)")
                self.play_btn.setEnabled(False)
        # -----------------------------

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(1.0)  # CRITICAL: Forces Ubuntu to unmute the widget
        self.player.setAudioOutput(self.audio_output)
        if decode_ok:
            self.player.setSource(QUrl.fromLocalFile(self.playback_file))
        self.player.playbackStateChanged.connect(self.update_btn_state)

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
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
    def __init__(self, content_widget, is_me=True, avatar_letter=""):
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
            item.setText(clean_name)
            self.header_label.setText(f"Chatting with: {clean_name}")
            self.save_node_names()


    def __init__(self, node_letter="A"):
        super().__init__()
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
            
        self.rx_read_pos = os.path.getsize(self.rx_file) if os.path.exists(self.rx_file) else 0
        self.rx_buffer = bytearray()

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
        self.sidebar.currentTextChanged.connect(lambda text: self.header_label.setText(f"Chatting with: {text}"))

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

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_incoming_messages)
        self.timer.start(500)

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
    
        

    def _push_widget(self, widget, is_me, target_id=None, avatar_letter=""):
        if target_id is None:
            target_id = self._get_selected_dest()
        if target_id not in self.chat_layouts:
            target_id = 255

        if not avatar_letter:
            avatar_letter = self.node_letter if is_me else "U"

        # Check if user is currently at the bottom BEFORE adding the new message
        sb = self.scroll_areas[target_id].verticalScrollBar()
        is_at_bottom = (sb.value() >= sb.maximum() - 25) or (sb.maximum() == 0)

        self.chat_layouts[target_id].addWidget(ChatBubble(widget, is_me, avatar_letter))
        QApplication.processEvents() 

        # We must defer the scroll math by a few milliseconds.
        # Otherwise, PyQt calculates sb.maximum() BEFORE the layout fully expands the new bubble.
        def update_scroll():
            if is_me or is_at_bottom:
                sb.setValue(sb.maximum())
                if target_id == self._get_selected_dest():
                    self.new_msg_btn.hide()
            elif target_id == self._get_selected_dest():
                # Otherwise, show the notification icon to the user
                self.new_msg_btn.show()

        QTimer.singleShot(20, update_scroll)

    def _push_text(self, text, is_me, target_id=None, avatar_letter=""):
        label = QLabel(text)
        label.setWordWrap(True)
        self._push_widget(label, is_me, target_id, avatar_letter)

    def _push_image(self, path, is_me, target_id=None, avatar_letter=""):
        pix = QPixmap(path)
        if not pix.isNull():
            label = QLabel()
            label.setPixmap(pix.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation))
            label.setStyleSheet("border-radius: 12px;")
            self._push_widget(label, is_me, target_id, avatar_letter)

    def _push_audio(self, path, is_me, target_id=None, avatar_letter=""):
        audio_widget = AudioPlayerWidget(path)
        self._push_widget(audio_widget, is_me, target_id, avatar_letter)

    def _push_video(self, path, is_me, target_id=None, avatar_letter=""):
        video_widget = VideoPlayerWidget(path)
        self._push_widget(video_widget, is_me, target_id, avatar_letter)

    def _write_tx(self, blob):
        if len(blob) > MAX_BLOB:
            raise ValueError(f"{len(blob)} bytes is over the {MAX_BLOB}-byte limit of one radio message")
        tmp = self.tx_file + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(blob)
        os.replace(tmp, self.tx_file)

    def send_text(self):
        text = self.input_field.text().strip()
        if not text: return
        try:
            dest_id = self._get_selected_dest()
            self._write_tx(pack_text(text, dest_id, self.node_id))
            self._push_text(text, is_me=True, target_id=dest_id)
            self.input_field.clear()
        except Exception as e:
            self._push_text(f"System Error: {e}", is_me=False, target_id=self._get_selected_dest(), avatar_letter="!")

    def send_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select File")
        if not path: return
        try:
            dest_id = self._get_selected_dest()
            ext = os.path.splitext(path)[1].lower()
            
            processed_path = path
            if ext in IMAGE_EXT: processed_path = compress_image(path)
            elif ext in AUDIO_EXT: processed_path = compress_audio(path)
            elif ext in VIDEO_EXT: processed_path = compress_video(path)

            self._write_tx(pack_file(processed_path, dest_id, self.node_id))
            
            if ext in IMAGE_EXT: self._push_image(processed_path, is_me=True, target_id=dest_id)
            elif ext in AUDIO_EXT: self._push_audio(processed_path, is_me=True, target_id=dest_id)
            elif ext in VIDEO_EXT: self._push_video(processed_path, is_me=True, target_id=dest_id)
            else: self._push_text(f"📄 Sent File: {os.path.basename(path)}", is_me=True, target_id=dest_id)
        except Exception as e:
            self._push_text(f"System Error: {e}", is_me=False, target_id=self._get_selected_dest(), avatar_letter="!")
            
    
    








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
        self.input_field.setPlaceholderText("Send a message.....")
        self.input_field.setEnabled(True)

    def _voice_error(self, text):
        self._push_text(text, is_me=False, target_id=self._get_selected_dest(), avatar_letter="!")

    def _release_mic(self):
        # disconnect the microphone so the system-tray mic icon disappears
        self.capture_session.setAudioInput(None)
        if self.audio_input:
            self.audio_input.deleteLater()
            self.audio_input = None
            

    def toggle_recording(self):
        if not self.is_recording:
            print("DEBUG DEFAULT MIC:", QMediaDevices.defaultAudioInput().description())
            print("ALL AVAILABLE MICS:", [dev.description() for dev in QMediaDevices.audioInputs()])
            if not QMediaDevices.audioInputs():
                self._voice_error("No microphone found. Check Ubuntu Settings > Sound > Input.")
                return
            self.voice_dest = self._get_selected_dest()       # the note goes to the chat it was recorded in

            # 1. Dynamically connect the microphone so it doesn't get stuck
            #self.audio_input = QAudioInput(self)
            # Search for the internal digital mic; fallback to default if not found
            mic_device = QMediaDevices.defaultAudioInput()
            for dev in QMediaDevices.audioInputs():
                if "Digital Microphone" in dev.description():
                    mic_device = dev
                    break

            self.audio_input = QAudioInput(mic_device, self)
            
            
            
            self.audio_input.setVolume(1.0)
            self.capture_session.setAudioInput(self.audio_input)

            # 2. Start Recording (unique file name every time)
            self.current_audio_file = os.path.join(
                tempfile.gettempdir(), f"sdr_rec_{self.node_letter}_{int(time.time() * 1000)}{self.rec_ext}")
            self.recorder.setOutputLocation(QUrl.fromLocalFile(self.current_audio_file))
            self.recorder.record()
            self.is_recording = True
            QTimer.singleShot(500, self._check_start_error)

            # UI Feedback
            self.record_btn.setText("⏹")
            self.record_btn.setStyleSheet(self._record_btn_style(True))
            self.input_field.setPlaceholderText("Recording... Click stop to send.")
            self.input_field.setEnabled(False)
        else:
            # stop() is asynchronous: the file is only complete once the recorder reports Stopped
            self.recorder.stop()
            self.is_recording = False
            self._reset_record_ui()
            self.stop_polls = 0
            self.stop_timer.start(100)

    def _check_start_error(self):
        if self.is_recording and self.recorder.error() != QMediaRecorder.Error.NoError:
            self.is_recording = False
            self._release_mic()
            self._reset_record_ui()
            self._voice_error(f"Recording could not start: {self.recorder.errorString()}")

    def _check_recorder_stopped(self):
        self.stop_polls += 1
        if self.recorder.error() != QMediaRecorder.Error.NoError:
            self.stop_timer.stop()
            self._release_mic()
            self._voice_error(f"Recording error: {self.recorder.errorString()}")
            return
        if self.recorder.recorderState() != QMediaRecorder.RecorderState.StoppedState and self.stop_polls < 50:
            return                                             # still writing (waits up to 5 s)
        self.stop_timer.stop()
        self._release_mic()
        self.send_recorded_voice()

    def send_recorded_voice(self):
        path = self.recorder.actualLocation().toLocalFile() or self.current_audio_file
        if not os.path.exists(path) or os.path.getsize(path) < 1000:
            self._voice_error("Voice recording failed: no audio was captured (too short, or the microphone is muted).")
            return

        try:
            dest_id = self.voice_dest
            processed_path = compress_voice_codec2(path)       # raises a readable error on failure
            self._write_tx(pack_file(processed_path, dest_id, self.node_id))
            self._push_audio(processed_path, is_me=True, target_id=dest_id)
        except Exception as e:
            self._voice_error(f"Voice Send Error: {e}")









    
    
    
    

    def check_incoming_messages(self):
        if not os.path.exists(self.rx_file): return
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

    def process_rx_buffer(self):
        while True:
            idx = self.rx_buffer.find(MAGIC)
            if idx == -1:
                self.rx_buffer.clear()
                break
            
            del self.rx_buffer[:idx]
            
            if len(self.rx_buffer) < 11: break 
            kind = self.rx_buffer[4:5]
            dest_id = self.rx_buffer[5]
            src_id = self.rx_buffer[6]
            payload_len = int.from_bytes(self.rx_buffer[7:11], 'big')
            total_len = 11 + payload_len
            
            if len(self.rx_buffer) < total_len: break 
            
            payload = self.rx_buffer[11:total_len]
            del self.rx_buffer[:total_len]
            
            target_chat_id = 255 if dest_id == 255 else src_id
            sender_letter = ID_TO_LETTER.get(src_id, str(src_id))
            
            if kind == b'T':
                msg_text = payload.decode('utf-8', errors='replace')
                self._push_text(msg_text, is_me=False, target_id=target_chat_id, avatar_letter=sender_letter)
            elif kind == b'F':
                nl = payload[0]
                name = payload[1:1+nl].decode('utf-8', errors='replace')
                data = payload[1+nl:]
                dest = os.path.join(self.downloads_dir, name)
                
                base, ext = os.path.splitext(dest)
                n = 1
                while os.path.exists(dest):
                    dest = f"{base}_{n}{ext}"
                    n += 1
                with open(dest, 'wb') as f:
                    f.write(data)
                    
                if ext.lower() in IMAGE_EXT:
                    self._push_image(dest, is_me=False, target_id=target_chat_id, avatar_letter=sender_letter)
                elif ext.lower() in AUDIO_EXT:
                    self._push_audio(dest, is_me=False, target_id=target_chat_id, avatar_letter=sender_letter)
                elif ext.lower() in VIDEO_EXT:
                    self._push_video(dest, is_me=False, target_id=target_chat_id, avatar_letter=sender_letter)
                else:
                    self._push_text(f"📄 File: {os.path.basename(dest)}", is_me=False, target_id=target_chat_id, avatar_letter=sender_letter)

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setFont(QFont("Ubuntu", 10)) 
    
    nodes = ["A", "B", "C", "D"]
    node_letter, ok = QInputDialog.getItem(None, "SDR Node Selection", "Select this device's Node Identity:", nodes, current=0, editable=False)
    if not ok or not node_letter: sys.exit(0)
    
    window = SmoothMessageUI(node_letter=node_letter)
    window.show()
    sys.exit(app.exec())
