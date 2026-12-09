import sys
import os
import glob
import shutil

from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QScrollArea, QLineEdit, QPushButton,
                             QLabel, QListWidget, QSpacerItem, QSizePolicy,
                             QFileDialog, QInputDialog) # Added QInputDialog
from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QFont, QPixmap, QDesktopServices

try:
    from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput
    HAVE_AUDIO = True
except Exception:
    HAVE_AUDIO = False

# ---------------------------------------------------------------------------
# ENVELOPE: b'SDRC' + dest_id(1) + type(1) + nonce(4) + payload
# ---------------------------------------------------------------------------
MAGIC = b'SDRC'
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'}
AUDIO_EXT = {'.wav', '.mp3', '.ogg', '.flac', '.m4a', '.aac'}
MAX_BYTES = 1_000_000 

def pack_text(text, dest_id):
    return MAGIC + bytes([dest_id]) + b'T' + os.urandom(4) + text.encode('utf-8')

def pack_file(path, dest_id):
    name = os.path.basename(path).encode('utf-8')[:255]
    with open(path, 'rb') as f:
        data = f.read()
    return MAGIC + bytes([dest_id]) + b'F' + os.urandom(4) + bytes([len(name)]) + name + data

def unpack(blob):
    """Returns ('text', str) or ('file', filename, bytes)."""
    if blob[:4] != MAGIC or len(blob) < 10:
        return ('text', blob.decode('utf-8', errors='ignore'))
    
    kind, rest = blob[5:6], blob[10:]
    if kind == b'T':
        return ('text', rest.decode('utf-8', errors='replace'))
    if kind == b'F' and rest:
        nl = rest[0]
        name = os.path.basename(rest[1:1 + nl].decode('utf-8', errors='replace')) or 'file.bin'
        return ('file', name, rest[1 + nl:])
    return ('text', '[unrecognised message]')

def bubble_style(is_me):
    if is_me:
        return """
            QLabel, QPushButton { background-color: #6366F1; color: white;
                border-top-left-radius: 18px; border-top-right-radius: 18px;
                border-bottom-left-radius: 18px; border-bottom-right-radius: 4px;
                padding: 12px 16px; font-size: 14px; text-align: left; }"""
    return """
        QLabel, QPushButton { background-color: #2D2D3F; color: #E2E8F0;
            border-top-left-radius: 18px; border-top-right-radius: 18px;
            border-bottom-left-radius: 4px; border-bottom-right-radius: 18px;
            padding: 12px 16px; font-size: 14px; text-align: left; }"""

class ChatBubble(QWidget):
    def __init__(self, content, is_me=True):
        super().__init__()
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 5, 0, 5)
        content.setStyleSheet(bubble_style(is_me))
        content.setMaximumWidth(450)
        spacer = QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        if is_me:
            layout.addSpacerItem(spacer)
            layout.addWidget(content)
        else:
            layout.addWidget(content)
            layout.addSpacerItem(spacer)
        self.setLayout(layout)

class SmoothMessageUI(QMainWindow):
    def __init__(self, node_id="A"):
        super().__init__()

        self.node_id = node_id.upper()
        home = os.path.expanduser('~')
        os.makedirs(f'{home}/Documents', exist_ok=True)
        
        self.tx_file = f'{home}/Documents/message_{self.node_id}.txt'
        self.rx_dir = f'{home}/rx_by_{self.node_id}'
        
        os.makedirs(self.rx_dir, exist_ok=True)
        self.files_dir = os.path.join(self.rx_dir, 'files')
        os.makedirs(self.files_dir, exist_ok=True)

        self.seen = set(glob.glob(os.path.join(self.rx_dir, 'received_*.bin')))
        self.sizes = {}
        self.players = []

        # --- MULTI-NODE ADDRESS BOOK ---
        self.address_book = {
            "Broadcast (All Nodes)": 255,
            "Node A": 10,
            "Node B": 11,
            "Node C": 12,
            "Node D": 13
        }
        # Remove self from contact list dynamically
        if f"Node {self.node_id}" in self.address_book:
            del self.address_book[f"Node {self.node_id}"]

        self.setWindowTitle(f"SDR Chat - Node {self.node_id}")
        self.resize(900, 650)
        self.setStyleSheet("background-color: #13131A;")

        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QHBoxLayout(main_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(280)
        self.sidebar.setStyleSheet("""
            QListWidget { background-color: #1A1A24; border: none; border-right: 1px solid #232330; outline: none; }
            QListWidget::item { padding: 18px 20px; border-bottom: 1px solid #232330; color: #A0A0B0; font-size: 14px; }
            QListWidget::item:hover { background-color: #22222E; }
            QListWidget::item:selected { background-color: #2D2D3F; color: #FFFFFF; border-left: 4px solid #6366F1; }
        """)
        
        for name in self.address_book.keys():
            self.sidebar.addItem(name)
        self.sidebar.setCurrentRow(0)

        chat_widget = QWidget()
        chat_layout = QVBoxLayout(chat_widget)
        chat_layout.setContentsMargins(0, 0, 0, 0)
        chat_layout.setSpacing(0)

        self.header = QLabel("Select a contact to begin")
        self.header.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.header.setStyleSheet("""
            QLabel { font-weight: bold; font-size: 16px; color: #E2E8F0; padding: 20px;
                     background-color: #1A1A24; border-bottom: 1px solid #232330; }
        """)
        
        self.sidebar.currentItemChanged.connect(self.update_header)
        self.update_header(self.sidebar.currentItem())

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setStyleSheet("""
            QScrollArea { border: none; background-color: transparent; }
            QScrollBar:vertical { border: none; background: #13131A; width: 8px; }
            QScrollBar::handle:vertical { background: #3F3F5A; min-height: 30px; border-radius: 4px; }
            QScrollBar::handle:vertical:hover { background: #6366F1; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { border: none; background: none; }
        """)

        self.messages_container = QWidget()
        self.messages_container.setStyleSheet("background-color: #13131A;")
        self.messages_layout = QVBoxLayout(self.messages_container)
        self.messages_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.messages_layout.setContentsMargins(20, 20, 20, 20)
        self.messages_layout.setSpacing(8)
        self.scroll_area.setWidget(self.messages_container)

        input_widget = QWidget()
        input_widget.setStyleSheet("background-color: #1A1A24; border-top: 1px solid #232330;")
        input_layout = QHBoxLayout(input_widget)
        input_layout.setContentsMargins(20, 15, 20, 20)

        self.attach_button = QPushButton("📎")
        self.attach_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.attach_button.setStyleSheet("""
            QPushButton { background-color: #232330; color: white; font-size: 16px; border-radius: 20px; padding: 8px 14px; }
            QPushButton:hover { background-color: #2D2D3F; }
        """)
        self.attach_button.clicked.connect(self.send_file)

        self.input_field = QLineEdit()
        self.input_field.setPlaceholderText("Type a message...")
        self.input_field.setStyleSheet("""
            QLineEdit { border: none; border-radius: 20px; padding: 10px 20px; background-color: #232330; color: #FFFFFF; font-size: 14px; }
            QLineEdit:focus { background-color: #2D2D3F; }
        """)
        self.input_field.returnPressed.connect(self.send_message)

        self.send_button = QPushButton("Send")
        self.send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_button.setStyleSheet("""
            QPushButton { background-color: #6366F1; color: white; font-weight: bold; font-size: 14px; border-radius: 20px; padding: 10px 24px; margin-left: 10px; }
            QPushButton:hover { background-color: #4F46E5; }
        """)
        self.send_button.clicked.connect(self.send_message)

        input_layout.addWidget(self.attach_button)
        input_layout.addWidget(self.input_field)
        input_layout.addWidget(self.send_button)

        chat_layout.addWidget(self.header)
        chat_layout.addWidget(self.scroll_area)
        chat_layout.addWidget(input_widget)
        main_layout.addWidget(self.sidebar)
        main_layout.addWidget(chat_widget)

        self.add_text(f"SDR Backend Initialized. Transmitting on {self.tx_file}.", is_me=False)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_incoming)
        self.timer.start(500)
        
    def update_header(self, current_item):
        if current_item:
            self.header.setText(f"Target: {current_item.text()} - SDR Link Active")

    def _push(self, widget, is_me):
        self.messages_layout.addWidget(ChatBubble(widget, is_me))
        QApplication.processEvents()
        sb = self.scroll_area.verticalScrollBar()
        sb.setValue(sb.maximum())

    def add_text(self, text, is_me):
        label = QLabel(text)
        label.setWordWrap(True)
        self._push(label, is_me)

    def add_file_bubble(self, path, is_me):
        ext = os.path.splitext(path)[1].lower()
        name = os.path.basename(path)

        if ext in IMAGE_EXT:
            pix = QPixmap(path)
            if not pix.isNull():
                label = QLabel()
                label.setPixmap(pix.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation))
                self._push(label, is_me)
                return

        if ext in AUDIO_EXT and HAVE_AUDIO:
            btn = QPushButton(f"▶  {name}")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            player = QMediaPlayer()
            out = QAudioOutput()
            player.setAudioOutput(out)
            player.setSource(QUrl.fromLocalFile(path))
            self.players.append((player, out))
            def toggle(_=None, p=player, b=btn, n=name):
                if p.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                    p.pause()
                    b.setText(f"▶  {n}")
                else:
                    p.play()
                    b.setText(f"⏸  {n}")
            btn.clicked.connect(toggle)
            player.mediaStatusChanged.connect(
                lambda s, b=btn, n=name: b.setText(f"▶  {n}") if s == QMediaPlayer.MediaStatus.EndOfMedia else None)
            self._push(btn, is_me)
            return

        btn = QPushButton(f"📄  {name}  (click to open)")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda _=None, p=path: QDesktopServices.openUrl(QUrl.fromLocalFile(p)))
        self._push(btn, is_me)

    def _write_tx(self, blob):
        tmp = self.tx_file + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(blob)
        os.replace(tmp, self.tx_file)

    def send_message(self):
        text = self.input_field.text().strip()
        if not text: return
        target_name = self.sidebar.currentItem().text()
        dest_id = self.address_book[target_name]
        try:
            self._write_tx(pack_text(text, dest_id))
            self.add_text(f"[{target_name}] {text}", is_me=True)
            self.input_field.clear()
        except Exception as e:
            self.add_text(f"System Error: {e}", is_me=False)

    def send_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose a file to send")
        if not path: return
        size = os.path.getsize(path)
        if size > MAX_BYTES:
            self.add_text(f"File too large.", is_me=False)
            return
        target_name = self.sidebar.currentItem().text()
        dest_id = self.address_book[target_name]
        try:
            self._write_tx(pack_file(path, dest_id))
            self.add_text(f"Sent file to [{target_name}]", is_me=True)
            self.add_file_bubble(path, is_me=True)
        except Exception as e:
            self.add_text(f"System Error: {e}", is_me=False)

    def check_incoming(self):
        for path in sorted(glob.glob(os.path.join(self.rx_dir, 'received_*.bin'))):
            if path in self.seen: continue
            try: size = os.path.getsize(path)
            except OSError: continue
            if self.sizes.get(path) != size:
                self.sizes[path] = size
                continue
            self.seen.add(path)
            try:
                with open(path, 'rb') as f:
                    blob = f.read()
                self.handle_blob(blob)
            except Exception as e:
                pass

    def handle_blob(self, blob):
        msg = unpack(blob)
        if msg[0] == 'text':
            for line in msg[1].split('\n'):
                if line.strip():
                    self.add_text(line.strip(), is_me=False)
            return
        _, name, data = msg
        dest = os.path.join(self.files_dir, name)
        base, ext = os.path.splitext(dest)
        n = 1
        while os.path.exists(dest):
            dest = f"{base}_{n}{ext}"
            n += 1
        with open(dest, 'wb') as f:
            f.write(data)
        self.add_file_bubble(dest, is_me=False)

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setFont(QFont("Ubuntu", 10))
    
    # --- DYNAMIC STARTUP PROMPT ---
    nodes = ["A", "B", "C", "D"]
    selected_node, ok = QInputDialog.getItem(None, "Node Selection", "Which Node is this machine?", nodes, 0, False)
    
    # Exit if the user clicks cancel or closes the dialog
    if not ok or not selected_node:
        sys.exit()
        
    window = SmoothMessageUI(node_id=selected_node)
    window.show()
    sys.exit(app.exec())
