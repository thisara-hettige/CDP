import sys
import os
import subprocess
import io
import tempfile
from PIL import Image

from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QScrollArea, QLineEdit, QPushButton,
                             QLabel, QListWidget, QSpacerItem, QSizePolicy, QFileDialog,
                             QStackedWidget, QInputDialog, QGraphicsDropShadowEffect, QFrame)
from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QFont, QPixmap, QColor
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput
from PyQt6.QtMultimediaWidgets import QVideoWidget

# --- 4-Node Map ---
NODE_MAP = {"A": 10, "B": 11, "C": 12, "D": 13}
ID_TO_LETTER = {10: "A", 11: "B", 12: "C", 13: "D"}

# --- Binary Envelope Protocol (11 Bytes Header) ---
MAGIC = b'SDRC'
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'}
AUDIO_EXT = {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac'}
VIDEO_EXT = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}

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

        self.player = QMediaPlayer()
        self.audio_output = QAudioOutput()
        self.player.setAudioOutput(self.audio_output)
        self.player.setSource(QUrl.fromLocalFile(filepath))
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

        self.player = QMediaPlayer()
        self.audio_output = QAudioOutput()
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
                    background: rgba(0, 120, 160, 0.2); 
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
                    background: rgba(25, 30, 40, 0.85); 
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

class SmoothMessageUI(QMainWindow):
    def __init__(self, node_letter="A"):
        super().__init__()
        self.node_letter = node_letter.upper()
        self.node_id = NODE_MAP[self.node_letter]
        
        home = os.path.expanduser('~')
        data_dir = f'{home}/Documents/data'
        os.makedirs(data_dir, exist_ok=True)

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
        
        self.contacts = [("Broadcast (All Nodes)", 255)]
        for letter, nid in NODE_MAP.items():
            if letter != self.node_letter:
                self.contacts.append((f"Node {letter}", nid))
                
        for name, _ in self.contacts:
            self.sidebar.addItem(name)
        self.sidebar.setCurrentRow(0)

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

        # --- New Message Notification Button ---
        self.new_msg_btn = QPushButton("⬇ New Message")
        self.new_msg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_msg_btn.setStyleSheet("""
            QPushButton {
                background: #00E5FF; color: black; font-weight: bold; border-radius: 12px; padding: 6px 12px;
            }
            QPushButton:hover { background: #00B4D8; }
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
        input_layout.addWidget(self.input_field)
        input_layout.addWidget(self.send_btn)

        chat_layout.addWidget(self.header_label)
        chat_layout.addWidget(self.chat_stack)
        chat_layout.addLayout(self.new_msg_layout)
        chat_layout.addWidget(input_widget)

        main_layout.addWidget(self.sidebar)
        main_layout.addWidget(chat_widget)

        self._push_text(f"UI Ready. Assigned Node {self.node_letter}.", is_me=False, target_id=255, avatar_letter="SYS")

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
        # Hide the button if the user scrolls within 20px of the bottom
        if sb.value() >= sb.maximum() - 20:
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
        is_at_bottom = sb.value() >= sb.maximum() - 20

        self.chat_layouts[target_id].addWidget(ChatBubble(widget, is_me, avatar_letter))
        QApplication.processEvents() 

        # Auto-scroll if it's our own message, OR if we were already at the bottom
        if is_me or is_at_bottom:
            sb.setValue(sb.maximum())
        elif target_id == self._get_selected_dest():
            # Otherwise, show the notification button to the user
            self.new_msg_btn.show()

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
