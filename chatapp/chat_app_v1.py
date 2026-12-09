import sys
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QScrollArea, QLineEdit, QPushButton,
                             QLabel, QListWidget, QSpacerItem, QSizePolicy)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont

class ChatBubble(QWidget):
    """Custom Widget to represent a single chat bubble."""
    def __init__(self, text, is_me=True):
        super().__init__()
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 5, 0, 5)

        self.label = QLabel(text)
        self.label.setWordWrap(True)
        self.label.setMaximumWidth(450)

        if is_me:
            # Smooth Indigo Bubble (Asymmetrical right-side corner)
            self.label.setStyleSheet("""
                QLabel {
                    background-color: #6366F1; 
                    color: white;
                    border-top-left-radius: 18px;
                    border-top-right-radius: 18px;
                    border-bottom-left-radius: 18px;
                    border-bottom-right-radius: 4px; 
                    padding: 12px 16px;
                    font-size: 14px;
                }
            """)
            layout.addSpacerItem(QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))
            layout.addWidget(self.label)
        else:
            # Smooth Slate Bubble (Asymmetrical left-side corner)
            self.label.setStyleSheet("""
                QLabel {
                    background-color: #2D2D3F;
                    color: #E2E8F0;
                    border-top-left-radius: 18px;
                    border-top-right-radius: 18px;
                    border-bottom-left-radius: 4px;
                    border-bottom-right-radius: 18px;
                    padding: 12px 16px;
                    font-size: 14px;
                }
            """)
            layout.addWidget(self.label)
            layout.addSpacerItem(QSpacerItem(40, 20, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))

        self.setLayout(layout)


class SmoothMessageUI(QMainWindow):
    """Main Application Window"""
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Chat")
        self.resize(900, 650)
        # Deep dark background for the main window
        self.setStyleSheet("background-color: #13131A;")

        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QHBoxLayout(main_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # --- 1. Sidebar (Contacts) ---
        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(280)
        self.sidebar.setStyleSheet("""
            QListWidget {
                background-color: #1A1A24;
                border: none;
                border-right: 1px solid #232330;
                outline: none;
            }
            QListWidget::item {
                padding: 18px 20px;
                border-bottom: 1px solid #232330;
                color: #A0A0B0;
                font-size: 14px;
            }
            QListWidget::item:hover {
                background-color: #22222E;
            }
            QListWidget::item:selected {
                background-color: #2D2D3F;
                color: #FFFFFF;
                border-left: 4px solid #6366F1;
            }
        """)
        contacts = ["Alice (Design Team)", "Project Delta", "Bob", "Server Logs"]
        self.sidebar.addItems(contacts)
        self.sidebar.setCurrentRow(0)

        # --- 2. Chat Area ---
        chat_widget = QWidget()
        chat_layout = QVBoxLayout(chat_widget)
        chat_layout.setContentsMargins(0, 0, 0, 0)
        chat_layout.setSpacing(0)

        # Chat Header
        header = QLabel("Alice (Design Team)")
        header.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.setStyleSheet("""
            QLabel {
                font-weight: bold;
                font-size: 16px;
                color: #E2E8F0;
                padding: 20px;
                background-color: #1A1A24;
                border-bottom: 1px solid #232330;
            }
        """)

        # Chat Messages Scroll Area (With custom sleek scrollbar)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setStyleSheet("""
            QScrollArea { 
                border: none; 
                background-color: transparent; 
            }
            QScrollBar:vertical {
                border: none;
                background: #13131A;
                width: 8px;
                margin: 0px 0px 0px 0px;
            }
            QScrollBar::handle:vertical {
                background: #3F3F5A;
                min-height: 30px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical:hover {
                background: #6366F1;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                border: none;
                background: none;
            }
        """)

        self.messages_container = QWidget()
        self.messages_container.setStyleSheet("background-color: #13131A;")
        self.messages_layout = QVBoxLayout(self.messages_container)
        self.messages_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.messages_layout.setContentsMargins(20, 20, 20, 20)
        self.messages_layout.setSpacing(8) # Tighter spacing between bubbles

        self.scroll_area.setWidget(self.messages_container)

        # Bottom Input Area
        input_widget = QWidget()
        input_widget.setStyleSheet("background-color: #1A1A24; border-top: 1px solid #232330;")
        input_layout = QHBoxLayout(input_widget)
        input_layout.setContentsMargins(20, 15, 20, 20)

        self.input_field = QLineEdit()
        self.input_field.setPlaceholderText("Type a message...")
        self.input_field.setStyleSheet("""
            QLineEdit {
                border: none;
                border-radius: 20px;
                padding: 10px 20px;
                background-color: #232330;
                color: #FFFFFF;
                font-size: 14px;
            }
            QLineEdit:focus {
                background-color: #2D2D3F;
            }
        """)
        self.input_field.returnPressed.connect(self.send_message)

        # Upgraded Send Button
        self.send_button = QPushButton("Send")
        self.send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_button.setStyleSheet("""
            QPushButton {
                background-color: #6366F1;
                color: white;
                font-weight: bold;
                font-size: 14px;
                border-radius: 20px;
                padding: 10px 24px;
                margin-left: 10px;
            }
            QPushButton:hover {
                background-color: #4F46E5;
            }
            QPushButton:pressed {
                background-color: #4338CA;
            }
        """)
        self.send_button.clicked.connect(self.send_message)

        input_layout.addWidget(self.input_field)
        input_layout.addWidget(self.send_button)

        # Assemble the UI components
        chat_layout.addWidget(header)
        chat_layout.addWidget(self.scroll_area)
        chat_layout.addWidget(input_widget)

        main_layout.addWidget(self.sidebar)
        main_layout.addWidget(chat_widget)

        # Mockup messages
        self.add_message("Hey, did you push the latest UI updates to the repo?", is_me=False)
        self.add_message("Just pushed them! The new dark mode should look incredibly smooth on Ubuntu now. 🐧", is_me=True)

    def add_message(self, text, is_me):
        """Creates a bubble and adds it to the chat layout."""
        bubble = ChatBubble(text, is_me)
        self.messages_layout.addWidget(bubble)
        
        QApplication.processEvents() 
        scrollbar = self.scroll_area.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def send_message(self):
        """Handles the event when the Send button or Enter key is pressed."""
        text = self.input_field.text().strip()
        if text:
            self.add_message(text, is_me=True)
            self.input_field.clear()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    
    # Using Ubuntu's native system font for a seamless OS integration
    app.setFont(QFont("Ubuntu", 10)) 
    
    window = SmoothMessageUI()
    window.show()
    sys.exit(app.exec())
