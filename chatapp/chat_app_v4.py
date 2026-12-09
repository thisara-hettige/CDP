import sys
import os
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QScrollArea, QLineEdit, QPushButton,
                             QLabel, QListWidget, QSpacerItem, QSizePolicy, QFileDialog)
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QFont, QPixmap
from PyQt6.QtWidgets import QInputDialog

# --- 4-Node Map ---
NODE_MAP = {"A": 10, "B": 11, "C": 12, "D": 13}

# --- Binary Envelope Protocol (10 Bytes Header) ---
# Header: b'SDRC' (4) + Type (1) + Dest (1) + Payload Length (4)
MAGIC = b'SDRC'
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'}

def pack_text(text, dest_id):
    payload = text.encode('utf-8')
    return MAGIC + b'T' + bytes([dest_id]) + len(payload).to_bytes(4, 'big') + payload

def pack_file(path, dest_id):
    name = os.path.basename(path).encode('utf-8')[:255]
    with open(path, 'rb') as f:
        file_bytes = f.read()
    payload = bytes([len(name)]) + name + file_bytes
    return MAGIC + b'F' + bytes([dest_id]) + len(payload).to_bytes(4, 'big') + payload

class ChatBubble(QWidget):
    def __init__(self, content_widget, is_me=True):
        super().__init__()
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 5, 0, 5)
        style = """
            QLabel { background-color: #6366F1; color: white;
            border-top-left-radius: 18px; border-top-right-radius: 18px;
            border-bottom-left-radius: 18px; border-bottom-right-radius: 4px; 
            padding: 12px 16px; font-size: 14px; }
        """ if is_me else """
            QLabel { background-color: #2D2D3F; color: #E2E8F0;
            border-top-left-radius: 18px; border-top-right-radius: 18px;
            border-bottom-left-radius: 4px; border-bottom-right-radius: 18px;
            padding: 12px 16px; font-size: 14px; }
        """
        content_widget.setStyleSheet(style)
        content_widget.setMaximumWidth(450)
        spacer = QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        if is_me:
            layout.addSpacerItem(spacer)
            layout.addWidget(content_widget)
        else:
            layout.addWidget(content_widget)
            layout.addSpacerItem(spacer)
        self.setLayout(layout)

class SmoothMessageUI(QMainWindow):
    def __init__(self, node_letter="A"):
        super().__init__()
        self.node_letter = node_letter.upper()
        self.node_id = NODE_MAP[self.node_letter]
        
        home = os.path.expanduser('~')
        # Universal paths so every laptop uses the exact same filenames
        self.tx_file = f'{home}/Documents/data/message.bin'
        self.rx_file = f'{home}/Documents/data/received.bin'
        self.downloads_dir = f'{home}/sdr_downloads_{self.node_letter}'
        os.makedirs(self.downloads_dir, exist_ok=True)
            
        self.rx_read_pos = os.path.getsize(self.rx_file) if os.path.exists(self.rx_file) else 0
        self.rx_buffer = bytearray()

        self.setWindowTitle(f"SDR Chat - Node {self.node_letter} (ID: {self.node_id})")
        self.resize(900, 650)
        self.setStyleSheet("background-color: #13131A;")

        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QHBoxLayout(main_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # --- Dynamic Sidebar ---
        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(280)
        self.sidebar.setStyleSheet("""
            QListWidget { background-color: #1A1A24; border: none; border-right: 1px solid #232330; outline: none; }
            QListWidget::item { padding: 18px 20px; border-bottom: 1px solid #232330; color: #A0A0B0; font-size: 14px; }
            QListWidget::item:selected { background-color: #2D2D3F; color: #FFFFFF; border-left: 4px solid #6366F1; }
        """)
        
        self.contacts = [("Broadcast (All Nodes)", 255)]
        for letter, nid in NODE_MAP.items():
            if letter != self.node_letter:
                self.contacts.append((f"Node {letter} (Private)", nid))
                
        for name, _ in self.contacts:
            self.sidebar.addItem(name)
        self.sidebar.setCurrentRow(0)

        chat_widget = QWidget()
        chat_layout = QVBoxLayout(chat_widget)
        chat_layout.setContentsMargins(0, 0, 0, 0)
        chat_layout.setSpacing(0)

        header = QLabel("4-Node TDMA Link Active")
        header.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.setStyleSheet("font-weight: bold; font-size: 16px; color: #E2E8F0; padding: 20px; background-color: #1A1A24; border-bottom: 1px solid #232330;")

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setStyleSheet("QScrollArea { border: none; background-color: transparent; }")

        self.messages_container = QWidget()
        self.messages_container.setStyleSheet("background-color: #13131A;")
        self.messages_layout = QVBoxLayout(self.messages_container)
        self.messages_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.messages_layout.setContentsMargins(20, 20, 20, 20)
        self.scroll_area.setWidget(self.messages_container)

        input_widget = QWidget()
        input_widget.setStyleSheet("background-color: #1A1A24; border-top: 1px solid #232330;")
        input_layout = QHBoxLayout(input_widget)
        
        self.attach_btn = QPushButton("📎")
        self.attach_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.attach_btn.setStyleSheet("background-color: #232330; color: white; font-size: 16px; border-radius: 20px; padding: 8px 14px;")
        self.attach_btn.clicked.connect(self.send_file)

        self.input_field = QLineEdit()
        self.input_field.setPlaceholderText("Type a message...")
        self.input_field.setStyleSheet("border: none; border-radius: 20px; padding: 10px 20px; background-color: #232330; color: #FFFFFF; font-size: 14px;")
        self.input_field.returnPressed.connect(self.send_text)

        self.send_btn = QPushButton("Send")
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.setStyleSheet("background-color: #6366F1; color: white; font-weight: bold; border-radius: 20px; padding: 10px 24px; margin-left: 10px;")
        self.send_btn.clicked.connect(self.send_text)

        input_layout.addWidget(self.attach_btn)
        input_layout.addWidget(self.input_field)
        input_layout.addWidget(self.send_btn)

        chat_layout.addWidget(header)
        chat_layout.addWidget(self.scroll_area)
        chat_layout.addWidget(input_widget)

        main_layout.addWidget(self.sidebar)
        main_layout.addWidget(chat_widget)

        self._push_text(f"SDR Backend Ready. Assigned TDD Slot for Node {self.node_letter}.", is_me=False)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_incoming_messages)
        self.timer.start(500)

    def _get_selected_dest(self):
        idx = self.sidebar.currentRow()
        return self.contacts[idx][1]

    def _push_widget(self, widget, is_me):
        self.messages_layout.addWidget(ChatBubble(widget, is_me))
        QApplication.processEvents() 
        sb = self.scroll_area.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _push_text(self, text, is_me):
        label = QLabel(text)
        label.setWordWrap(True)
        self._push_widget(label, is_me)

    def _push_image(self, path, is_me):
        pix = QPixmap(path)
        if not pix.isNull():
            label = QLabel()
            label.setPixmap(pix.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation))
            self._push_widget(label, is_me)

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
            self._write_tx(pack_text(text, dest_id))
            target_name = [name for name, nid in self.contacts if nid == dest_id][0]
            self._push_text(f"[To: {target_name}]\n{text}", is_me=True)
            self.input_field.clear()
        except Exception as e:
            self._push_text(f"System Error: {e}", is_me=False)

    def send_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select Image or File")
        if not path: return
        try:
            dest_id = self._get_selected_dest()
            self._write_tx(pack_file(path, dest_id))
            ext = os.path.splitext(path)[1].lower()
            if ext in IMAGE_EXT:
                self._push_image(path, is_me=True)
            else:
                self._push_text(f"📄 Sent File: {os.path.basename(path)}", is_me=True)
        except Exception as e:
            self._push_text(f"System Error: {e}", is_me=False)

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
            
            # --- 10 Byte Header Parsing ---
            if len(self.rx_buffer) < 10: break 
            kind = self.rx_buffer[4:5]
            # byte 5 is dest_id, but the SDR already filtered it for us.
            payload_len = int.from_bytes(self.rx_buffer[6:10], 'big')
            total_len = 10 + payload_len
            
            if len(self.rx_buffer) < total_len: break 
            
            payload = self.rx_buffer[10:total_len]
            del self.rx_buffer[:total_len]
            
            if kind == b'T':
                self._push_text(payload.decode('utf-8', errors='replace'), is_me=False)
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
                    self._push_image(dest, is_me=False)
                else:
                    self._push_text(f"📄 Received File: {os.path.basename(dest)}", is_me=False)



if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setFont(QFont("Ubuntu", 10)) 
    
    # --- Startup Popup Dialog to Select Node ---
    nodes = ["A", "B", "C", "D"]
    node_letter, ok = QInputDialog.getItem(
        None, 
        "SDR Node Selection", 
        "Select this device's Node Identity:", 
        nodes, 
        current=0, 
        editable=False
    )
    
    # If the user clicks cancel or closes the popup, safely exit the application
    if not ok or not node_letter:
        sys.exit(0)
    
    # Initialize the UI with the selected node letter (A, B, C, or D)
    window = SmoothMessageUI(node_letter=node_letter)
    window.show()
    sys.exit(app.exec())
