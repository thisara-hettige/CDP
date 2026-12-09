import sys
import re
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
                             QStackedWidget, QInputDialog, QMessageBox, QFrame, QMenu, QListWidgetItem)
from PyQt6.QtCore import Qt, QTimer, QUrl, QRectF, QPointF, QPoint, QSize, QThread, pyqtSignal, QLockFile
from PyQt6.QtGui import QFont, QPixmap, QColor, QPainter, QPainterPath, QPen, QPolygonF, QDesktopServices, QImage
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput, QMediaRecorder, QMediaCaptureSession, QAudioInput, QMediaFormat, QMediaDevices, QVideoSink
from PyQt6.QtMultimediaWidgets import QVideoWidget

# --- 4-Node Map ---
NODE_MAP = {"A": 10, "B": 11, "C": 12, "D": 13}
ID_TO_LETTER = {10: "A", 11: "B", 12: "C", 13: "D"}

# --- Binary Envelope: 11-byte header + payload + 8-byte signature ---
MAGIC = b'SDRC'
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'}
AUDIO_EXT = {'.mp3', '.wav', '.ogg', '.opus', '.m4a', '.flac', '.aac'}
VIDEO_EXT = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
MAX_BLOB = 255 * 255        # largest message the framer can send: 255 chunks x 255 bytes = 65,025
MAC_LEN = 8                 # signature bytes appended to every message
RX_STALL_SECONDS = 10       # a half-received message older than this is dropped
MAX_AUDIO_SECONDS = 180     # attached audio is cut here (the user is told)
AUDIO_MAX_PARTS = 3         # long audio is compressed harder so it needs at most this many parts
MAX_VIDEO_SECONDS = 30      # attached video is cut here (the user is told)
# Anything bigger than one radio message is split into parts that are sent one after another
# and joined again by the receiver.
PART_DATA = 60000           # file bytes per part (one part = one radio message)
MAX_PARTS = 50              # 50 x 60 kB = 3 MB, the largest file the app will send
SECONDS_PER_PART = 15       # rough air time of one part, only used for the time estimate shown
PART_TIMEOUT = 120          # a part waits this long for its delivery result (a full message takes longer)
PART_STALL_SECONDS = 600    # a half-received file whose next part does not come within this is dropped
LOAD_TIMEOUT = 20           # seconds to wait until the radio says it picked a message up
OUTBOX_TIMEOUT = 45         # seconds to wait for a delivery result before sending the next message
BCAST_RELEASE_SECONDS = 10  # a broadcast that is on air this long no longer holds up the next queued message
                            # (a switched-off node never ACKs, so waiting for the framer's give-up wastes ~60 s)
HISTORY_REPLAY = 200        # how many old bubbles are restored at start-up

# --- Voice notes are sent as plain WAV files (no Codec2) ---
# One radio message holds at most MAX_BLOB bytes, so the WAV format decides how long a voice note can be:
#   pcm_s16le  16-bit PCM    16000 bytes/s  ->  about  3 s   (best quality, very short)
#   pcm_mulaw   8-bit mu-law   8000 bytes/s  ->  about  7 s   (clear, standard WAV)  <- default
#   adpcm_ima_wav 4-bit ADPCM  4000 bytes/s  ->  about 15 s   (longer, slightly more hiss)
VOICE_WAV_CODEC = 'pcm_mulaw'
VOICE_WAV_RATE = 8000
VOICE_BYTES_PER_SEC = {'pcm_s16le': 2 * VOICE_WAV_RATE, 'pcm_mulaw': VOICE_WAV_RATE,
                       'adpcm_ima_wav': VOICE_WAV_RATE // 2}[VOICE_WAV_CODEC]
VOICE_PREFIX = 'voice_'      # voice-note WAV files are named voice_<time>.wav (this is how the app tells them apart)
MAX_VOICE_SECONDS = (MAX_BLOB - 2000) // VOICE_BYTES_PER_SEC     # voice notes stop by themselves here (2000 = headers margin)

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

def key_fingerprint(key):
    """4 characters that identify the key without revealing it: compare them on all nodes."""
    return hashlib.sha256(key).hexdigest()[:4].upper()

def pid_alive(pid):
    """Is the flow graph process with this id still running?"""
    return os.path.exists(f"/proc/{pid}")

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

MEDIA_SUBDIRS = {'image': 'images', 'audio': 'audio', 'voice': 'voice', 'video': 'video', 'file': 'files'}

def media_kind(filename):
    """'image' / 'audio' / 'voice' / 'video' / 'file' from a file name."""
    name = os.path.basename(filename).lower()
    ext = os.path.splitext(name)[1]
    if name.startswith(VOICE_PREFIX) and ext == '.wav':
        return 'voice'
    return ('image' if ext in IMAGE_EXT else 'audio' if ext in AUDIO_EXT
            else 'video' if ext in VIDEO_EXT else 'file')

def fmt_ts(epoch):
    lt = time.localtime(epoch)
    if time.strftime("%Y%m%d", lt) == time.strftime("%Y%m%d"):
        return time.strftime("%H:%M", lt)
    return time.strftime("%d %b %H:%M", lt)

# --- Encryption (group key from key.txt) ---
# The payload (text, or file name + file) is encrypted; the 11-byte header stays readable because the
# radio needs the destination. Cipher: HMAC-SHA256 in counter mode with a random 12-byte nonce per
# message (standard library only). The signature (make_mac) is computed over the ENCRYPTED envelope,
# so a changed or forged message is rejected before anything is decrypted.
# Kinds: b't' / b'f' = encrypted text / file.  b'T' / b'F' = old unencrypted format (still accepted).
ENC_TEXT, ENC_FILE = b't', b'f'
ENC_PART = b'p'             # one part of a large file (encrypted)
NONCE_LEN = 12

def _keystream_xor(data, nonce):
    if not data:
        return b''
    k = hashlib.sha256(b'sdr-chat-encryption|' + AUTH_KEY).digest()     # separate key from the signature key
    blocks = [hmac.new(k, nonce + i.to_bytes(4, 'big'), hashlib.sha256).digest()
              for i in range((len(data) + 31) // 32)]
    ks = b''.join(blocks)[:len(data)]
    return (int.from_bytes(data, 'big') ^ int.from_bytes(ks, 'big')).to_bytes(len(data), 'big')

def encrypt_payload(payload):
    nonce = os.urandom(NONCE_LEN)
    return nonce + _keystream_xor(payload, nonce)

def decrypt_payload(blob):
    if len(blob) < NONCE_LEN:
        raise ValueError("encrypted message is too short")
    return _keystream_xor(blob[NONCE_LEN:], blob[:NONCE_LEN])

def pack_text(text, dest_id, src_id):
    payload = encrypt_payload(text.encode('utf-8'))
    env = MAGIC + ENC_TEXT + bytes([dest_id, src_id]) + len(payload).to_bytes(4, 'big') + payload
    return env + make_mac(env)

def pack_part(file_id, idx, total, name, data, dest_id, src_id):
    """One part of a large file: file id (4) + part index (1) + number of parts (1) + name + data."""
    nb = name.encode('utf-8')[:255]
    payload = encrypt_payload(file_id + bytes([idx, total, len(nb)]) + nb + data)
    env = MAGIC + ENC_PART + bytes([dest_id, src_id]) + len(payload).to_bytes(4, 'big') + payload
    return env + make_mac(env)

def fmt_duration(seconds):
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 90 else f"{round(seconds / 60)} min"

def pack_file(path, dest_id, src_id):
    name = os.path.basename(path).encode('utf-8')[:255]
    with open(path, 'rb') as f:
        file_bytes = f.read()
    payload = encrypt_payload(bytes([len(name)]) + name + file_bytes)
    env = MAGIC + ENC_FILE + bytes([dest_id, src_id]) + len(payload).to_bytes(4, 'big') + payload
    return env + make_mac(env)


# --- SDR Media Compression Helpers ---
# Every helper returns (path, note). note is "" or a sentence telling the user what was cut.
# Every helper raises an error with a readable reason instead of quietly returning the big original.
def run_cmd(cmd, what):
    if shutil.which(cmd[0]) is None:
        raise RuntimeError(f"'{cmd[0]}' is not installed (sudo apt install ffmpeg)")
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

def compress_audio(input_path, max_bytes=PART_DATA * MAX_PARTS):
    """Audio -> mono Opus. Opus sounds far better than AAC at these low rates, so the bit rate can be
    small: a clip of up to 20 s fits in ONE radio message at 24 kb/s, and anything longer is squeezed
    (16 kb/s, down to 8 kb/s at most) so it never needs more than AUDIO_MAX_PARTS parts - about as
    long to send as a video."""
    note = ""
    dur = media_duration(input_path)
    if dur and dur > MAX_AUDIO_SECONDS + 0.5:
        note = f"The audio is {dur:.0f} s long, only the first {MAX_AUDIO_SECONDS} s were sent."
    secs = min(dur, MAX_AUDIO_SECONDS) if dur else MAX_AUDIO_SECONDS
    if secs <= 20:
        kbps = 24
    else:
        kbps = int(max(8, min(16, AUDIO_MAX_PARTS * (PART_DATA - 1500) * 8 / secs / 1000)))
    stamp = int(time.time() * 1000)
    common = ['ffmpeg', '-y', '-i', input_path, '-t', str(MAX_AUDIO_SECONDS), '-vn', '-map_metadata', '-1', '-ac', '1']
    out = work_file(f"audio_{stamp}.opus")
    try:
        run_cmd(common + ['-c:a', 'libopus', '-b:a', f'{kbps}k', '-vbr', 'constrained',
                          '-application', 'audio', '-fs', str(max_bytes), out], "audio compression")
    except RuntimeError:
        # this ffmpeg has no Opus encoder: AAC instead (needs a little more data for the same sound)
        out = work_file(f"audio_{stamp}.m4a")
        run_cmd(common + ['-ar', '16000', '-c:a', 'aac', '-b:a', f'{min(kbps, 16)}k',
                          '-fs', str(max_bytes), out], "audio compression")
    return out, note

def compress_video(input_path, max_bytes=PART_DATA * MAX_PARTS):
    note = ""
    dur = media_duration(input_path)
    if dur and dur > MAX_VIDEO_SECONDS + 0.5:
        note = f"The video is {dur:.0f} s long, only the first {MAX_VIDEO_SECONDS} s were sent."
    out = work_file(f"video_{int(time.time() * 1000)}.mp4")
    run_cmd(['ffmpeg', '-y', '-i', input_path, '-t', str(MAX_VIDEO_SECONDS), '-vf', 'scale=-2:144', '-r', '10',
             '-c:v', 'libx264', '-crf', '38', '-maxrate', '40k', '-bufsize', '80k', '-preset', 'ultrafast',
             '-pix_fmt', 'yuv420p', '-profile:v', 'baseline', '-movflags', '+faststart',
             '-c:a', 'aac', '-b:a', '16k', '-ac', '1', '-fs', str(max_bytes), out], "video compression")
    return out, note

def compress_voice_wav(input_path):
    """Voice note -> small mono WAV (see VOICE_WAV_CODEC), cleaned up so it sounds clear."""
    out = work_file(f"{VOICE_PREFIX}{int(time.time() * 1000)}.wav")
    voice_filter = (
        'highpass=f=120,'              # remove rumble / mic handling noise
        'lowpass=f=3800,'              # nothing useful above the 8 kHz sample rate's limit
        'afftdn=nf=-30,'               # reduce steady background noise
        'dynaudnorm=f=150:g=9,'        # even out quiet and loud parts
        'alimiter=limit=0.89:level=0'  # no clipping
    )
    run_cmd(['ffmpeg', '-y', '-i', input_path, '-t', str(MAX_VOICE_SECONDS),
             '-ac', '1', '-af', voice_filter,
             '-ar', str(VOICE_WAV_RATE), '-resampler', 'soxr',
             '-c:a', VOICE_WAV_CODEC, '-fflags', '+bitexact', '-flags:a', '+bitexact',
             '-fs', str(MAX_BLOB - 2000), out], "voice conversion")
    if not os.path.exists(out) or os.path.getsize(out) < 100:
        raise RuntimeError("voice conversion produced an empty file")
    return out, ""


# --- Look & feel (WhatsApp-like dark and light themes) ---
THEMES = {
    'dark': dict(window='#0B141A', panel='#111B21', header='#202C33', border='#222D34', divider='#222D34',
                 chat_bg='#0B141A', doodle=(255, 255, 255, 16), overlay=(11, 20, 26, 150),
                 out='#005C4B', inc='#202C33', text='#E9EDEF', sub='#8696A0', meta='#A5B4BC', icon='#AEBAC1',
                 accent='#00A884', accent_hover='#06CF9C', badge_fg='#111B21', input='#2A3942',
                 hover='#202C33', selected='#2A3942', scroll='#374045',
                 sys_bg='#182229', sys_fg='#8696A0', notice_bg='#182229', notice_fg='#FFD279', warn_fg='#F7A08A'),
    'light': dict(window='#F0F2F5', panel='#FFFFFF', header='#F0F2F5', border='#D1D7DB', divider='#E9EDEF',
                  chat_bg='#EFEAE2', doodle=(0, 0, 0, 14), overlay=(255, 255, 255, 70),
                  out='#D9FDD3', inc='#FFFFFF', text='#111B21', sub='#667781', meta='#667781', icon='#54656F',
                  accent='#00A884', accent_hover='#008069', badge_fg='#FFFFFF', input='#FFFFFF',
                  hover='#F5F6F6', selected='#F0F2F5', scroll='#C4C9CC',
                  sys_bg='#FFFFFF', sys_fg='#54656F', notice_bg='#FFEECD', notice_fg='#54656F', warn_fg='#B5452F'),
}
NODE_COLORS = {'dark':  {10: '#53BDEB', 11: '#FFB86C', 12: '#C792EA', 13: '#25D366'},
               'light': {10: '#1F7AEC', 11: '#D35400', 12: '#8E44AD', 13: '#008069'}}


def build_qss(name):
    t, c = THEMES[name], NODE_COLORS[name]
    per_node = "".join(
        f"QLabel#senderName[node=\"{n}\"] {{ color: {col}; }}\n"
        f"QLabel#avatar[node=\"{n}\"] {{ background: {col}; }}\n" for n, col in c.items())
    return f"""
    QWidget#root {{ background: {t['window']}; }}
    QWidget#sidebar {{ background: {t['panel']}; border-right: 1px solid {t['border']}; }}
    QWidget#sidebarHeader, QWidget#chatHeader, QWidget#inputBar {{ background: {t['header']}; }}
    QLabel#appTitle {{ color: {t['text']}; font-size: 18px; font-weight: bold; }}
    QLabel#appSub, QLabel#chatSub {{ color: {t['sub']}; font-size: 12px; }}
    QLabel#radioOn {{ color: {t['accent']}; font-size: 12px; }}
    QLabel#radioOff {{ color: #F15C6D; font-size: 12px; }}
    QLabel#chatTitle {{ color: {t['text']}; font-size: 15px; font-weight: 600; }}
    QListWidget#contacts {{ background: {t['panel']}; border: none; outline: none; }}
    QListWidget#contacts::item {{ border-bottom: 1px solid {t['divider']}; }}
    QListWidget#contacts::item:hover {{ background: {t['hover']}; }}
    QListWidget#contacts::item:selected {{ background: {t['selected']}; }}
    QLabel#rowName {{ color: {t['text']}; font-size: 15px; background: transparent; }}
    QLabel#rowPreview {{ color: {t['sub']}; font-size: 13px; background: transparent; }}
    QLabel#rowTime {{ color: {t['sub']}; font-size: 11px; background: transparent; }}
    QLabel#rowTime[unread="true"] {{ color: {t['accent']}; }}
    QLabel#badge {{ background: {t['accent']}; color: {t['badge_fg']}; border-radius: 10px;
                    font-size: 11px; font-weight: bold; padding: 0 6px; }}
    QLabel#avatar {{ color: white; font-weight: bold; background: {t['accent']}; }}
    QLabel#avatar[node="255"] {{ background: {t['accent']}; }}
    QFrame#bubbleIn {{ background: {t['inc']}; border-radius: 8px; border-top-left-radius: 0px; }}
    QFrame#bubbleOut {{ background: {t['out']}; border-radius: 8px; border-top-right-radius: 0px; }}
    QLabel#msgText {{ color: {t['text']}; font-size: 14px; background: transparent; }}
    QLabel#msgImage {{ background: transparent; }}
    QLabel#meta {{ color: {t['meta']}; font-size: 11px; background: transparent; }}
    QLabel#tick {{ color: {t['meta']}; font-size: 12px; font-weight: bold; background: transparent; }}
    QLabel#tick[state="delivered"] {{ color: #53BDEB; }}
    QLabel#tick[state="failed"] {{ color: #F15C6D; }}
    QLabel#senderName {{ font-size: 13px; font-weight: 600; background: transparent; }}
    QLabel#sysMsg {{ background: {t['sys_bg']}; color: {t['sys_fg']}; border-radius: 7px; padding: 5px 12px; font-size: 12px; }}
    QLabel#sysMsg[kind="error"] {{ color: #F15C6D; }}
    QLabel#encNotice {{ background: {t['notice_bg']}; color: {t['notice_fg']}; border-radius: 7px; padding: 6px 12px; font-size: 12px; }}
    QLabel#encNotice[secure="false"] {{ color: {t['warn_fg']}; }}
    QLineEdit#msgInput {{ background: {t['input']}; color: {t['text']}; border: none; border-radius: 8px;
                          padding: 0 14px; font-size: 15px; }}
    QPushButton#iconBtn {{ background: transparent; color: {t['icon']}; border: none; border-radius: 21px; font-size: 20px; }}
    QPushButton#iconBtn:hover {{ background: {t['hover']}; }}
    QPushButton#iconBtn[recording="true"] {{ color: #F15C6D; }}
    QPushButton#iconBtn:disabled {{ color: {t['divider']}; }}
    QPushButton#sendBtn {{ background: {t['accent']}; color: white; border: none; border-radius: 21px; font-size: 17px; }}
    QPushButton#sendBtn:hover {{ background: {t['accent_hover']}; }}
    QPushButton#scrollBtn {{ background: {t['header']}; color: {t['icon']}; border-radius: 20px; font-size: 18px;
                             border: 1px solid {t['border']}; }}
    QPushButton#playBtn {{ background: {t['accent']}; color: white; border: none; border-radius: 16px; font-weight: bold; }}
    QPushButton#playBtn:disabled {{ background: {t['divider']}; }}
    QPushButton#mediaBtn {{ background: {t['accent']}; color: white; border: none; border-radius: 8px; padding: 6px; font-weight: bold; }}
    QScrollArea {{ background: transparent; border: none; }}
    QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {t['scroll']}; border-radius: 4px; min-height: 30px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}
    QMenu {{ background: {t['panel']}; color: {t['text']}; border: 1px solid {t['border']}; padding: 6px 0; }}
    QMenu::item {{ padding: 8px 28px 8px 18px; }}
    QMenu::item:selected {{ background: {t['hover']}; }}
    QMenu::item:disabled {{ color: {t['sub']}; }}
    QMenu::separator {{ height: 1px; background: {t['divider']}; margin: 5px 0; }}
    QMenu::indicator {{ width: 14px; height: 14px; }}
    QMessageBox, QInputDialog, QFileDialog {{ background: {t['panel']}; }}
    QMessageBox QLabel, QInputDialog QLabel {{ color: {t['text']}; }}
    QInputDialog QLineEdit {{ background: {t['input']}; color: {t['text']}; border: 1px solid {t['border']};
                              border-radius: 6px; padding: 5px; }}
    QMessageBox QPushButton, QInputDialog QPushButton {{ background: {t['header']}; color: {t['text']};
        border: 1px solid {t['border']}; border-radius: 6px; padding: 6px 14px; min-width: 70px; }}
    QMessageBox QPushButton:hover, QInputDialog QPushButton:hover {{ background: {t['hover']}; }}
    QToolTip {{ background: {t['header']}; color: {t['text']}; border: 1px solid {t['border']}; padding: 4px; }}
    """ + per_node


def repolish(w):
    w.style().unpolish(w)
    w.style().polish(w)


def fit_label_width(label, text, max_width, px=14):
    """A word-wrapping QLabel asks for a very narrow width; give it the width of its text (up to
    max_width) so short messages sit on one line like in WhatsApp."""
    f = label.font()
    f.setPixelSize(px)
    label.setFont(f)
    fm = label.fontMetrics()
    widest = max((fm.horizontalAdvance(line) for line in text.split("\n")), default=0)
    label.setMinimumWidth(min(widest + 6, max_width))


def make_avatar(text, node, size):
    a = QLabel(text)
    a.setObjectName("avatar")
    a.setProperty("node", str(node))
    a.setFixedSize(size, size)
    a.setAlignment(Qt.AlignmentFlag.AlignCenter)
    a.setStyleSheet(f"border-radius: {size // 2}px; font-size: {int(size * 0.42)}px;")
    return a


# --- Custom UI Widgets ---
class AudioPlayerWidget(QWidget):
    _playing = None          # the bubble that is playing right now (only one at a time)

    def __init__(self, filepath):
        super().__init__()
        self.filepath = filepath
        name = os.path.basename(filepath).lower()
        self.is_voice = name.startswith(VOICE_PREFIX) and name.endswith('.wav')
        self.needs_decode = self.is_voice or name.endswith(('.opus', '.ogg'))   # played via a WAV copy
        self.prepared = False
        self.playback_file = filepath

        layout = QHBoxLayout()
        layout.setContentsMargins(5, 5, 5, 5)

        self.play_btn = QPushButton("▶")
        self.play_btn.setFixedSize(30, 30)
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.setObjectName("playBtn")
        self.play_btn.setFixedSize(32, 32)
        self.play_btn.clicked.connect(self.toggle_play)

        if self.is_voice:
            try:
                secs = max(1, round(os.path.getsize(filepath) / VOICE_BYTES_PER_SEC))
            except OSError:
                secs = 0
            title = f"🎤 Voice note  {secs // 60}:{secs % 60:02d}"
        else:
            title = f"🎵 {os.path.basename(filepath)}"
        self.label = QLabel(title)
        self.label.setObjectName("msgText")

        layout.addWidget(self.play_btn)
        layout.addWidget(self.label)
        self.setLayout(layout)

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(1.0)  # CRITICAL: Forces Ubuntu to unmute the widget
        self.player.setAudioOutput(self.audio_output)
        self.player.playbackStateChanged.connect(self.update_btn_state)
        if not self.needs_decode:
            self.player.setSource(QUrl.fromLocalFile(filepath))
            self.prepared = True

    def _prepare(self):
        """Voice WAV -> 44.1 kHz 16-bit WAV with light clean-up, done the first time the note is played."""
        work = tempfile.mkdtemp(prefix="dec_", dir=work_dir())     # own folder per bubble: nothing gets overwritten
        wav = os.path.join(work, "voice.wav")
        try:
            play_filter = (
                'highpass=f=100,'
                'dynaudnorm=f=150:g=7,'           # loud, even volume
                'volume=1.3,alimiter=limit=0.95:level=0'
            )
            af = ['-af', play_filter] if self.is_voice else []          # music / audio files: no voice clean-up
            run_cmd(['ffmpeg', '-y', '-i', self.filepath] + af +
                    ['-ac', '1', '-ar', '44100', '-resampler', 'soxr', '-c:a', 'pcm_s16le', wav], "audio conversion")
        except Exception as e:
            self.label.setText(f"⚠ Audio could not be played: {e}")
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
    """Video bubble. Frames are drawn into a plain QLabel (QVideoSink) instead of a QVideoWidget:
    QVideoWidget uses a native window that stays blank inside the chat's scroll area / styled bubbles
    on both Linux and Windows. Double-click the picture to open the video in the system player."""
    W, H = 256, 144
    _playing = None

    def __init__(self, filepath):
        super().__init__()
        self.filepath = filepath
        layout = QVBoxLayout()
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(6)

        self.screen = QLabel()
        self.screen.setFixedSize(self.W, self.H)
        self.screen.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.screen.setStyleSheet("background: #000; color: #ddd; border-radius: 6px; font-size: 13px;")
        self.screen.setCursor(Qt.CursorShape.PointingHandCursor)
        self.screen.setToolTip("Click to play, double-click to open in your video player")
        self.screen.mousePressEvent = lambda e: self.toggle_play()
        self.screen.mouseDoubleClickEvent = lambda e: self.open_external()
        self.poster = self._make_poster()
        self._show_poster()

        self.sink = QVideoSink(self)
        self.sink.videoFrameChanged.connect(self._on_frame)
        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(1.0)
        self.player.setAudioOutput(self.audio_output)
        self.player.setVideoSink(self.sink)
        self.player.setSource(QUrl.fromLocalFile(filepath))
        self.player.playbackStateChanged.connect(self.update_btn_state)
        self.player.mediaStatusChanged.connect(self._on_status)
        self.player.errorOccurred.connect(self._on_error)

        self.play_btn = QPushButton("▶ Play Media")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.setObjectName("mediaBtn")
        self.play_btn.clicked.connect(self.toggle_play)

        layout.addWidget(self.screen)
        layout.addWidget(self.play_btn)
        self.setLayout(layout)

    def _make_poster(self):
        """First frame as a still picture, so the bubble is not an empty box before playing."""
        try:
            work = tempfile.mkdtemp(prefix="vid_", dir=work_dir())
            jpg = os.path.join(work, "poster.jpg")
            run_cmd(['ffmpeg', '-y', '-i', self.filepath, '-frames:v', '1', '-q:v', '4', jpg], "video preview")
            pm = QPixmap(jpg)
            if not pm.isNull():
                return pm.scaled(self.W, self.H, Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
        except Exception:
            pass
        return None

    def _show_poster(self):
        if self.poster is not None:
            self.screen.setPixmap(self.poster)
        else:
            self.screen.setText("🎬 Video")

    def _on_frame(self, frame):
        if not frame.isValid():
            return
        img = frame.toImage()
        if img.isNull():
            return
        self.screen.setPixmap(QPixmap.fromImage(img).scaled(
            self.W, self.H, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def _on_status(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self.player.stop()
            self.player.setPosition(0)
            self._show_poster()
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._on_error(None, "this video can't be played here")

    def _on_error(self, err, msg):
        self.screen.setPixmap(QPixmap())
        self.screen.setText(f"⚠ {msg or 'video error'}\nDouble-click to open it")

    def open_external(self):
        self.player.pause()
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.filepath))

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
            return
        other = VideoPlayerWidget._playing
        if other is not None and other is not self:
            try:
                other.player.pause()
            except RuntimeError:            # that bubble no longer exists
                pass
        VideoPlayerWidget._playing = self
        self.player.play()

    def update_btn_state(self, state):
        self.play_btn.setText("⏸ Pause" if state == QMediaPlayer.PlaybackState.PlayingState else "▶ Play Media")

class ChatBubble(QWidget):
    """One message. Group chat: incoming messages show the sender's saved name (and avatar).
    Direct chat: just the bubble. My own messages carry the delivery ticks."""

    # 🕓 waiting for the radio   ✓ on air (picked up by the radio)   ✓✓ delivered (ACKed)   ✗ not sent
    TICKS = {
        'pending':   ('🕓', 'Waiting for the radio'),
        'sent':      ('✓', 'Sent by the radio'),
        'delivered': ('✓✓', 'Delivered'),
        'failed':    ('✗', 'Not sent: the radio did not pick it up. Double-click the message to send it again.'),
    }
    on_double_click = None     # set while a message can be re-sent (✗)

    def __init__(self, content_widget, is_me=True, ts="", group=False, sender_id=None, sender_name=""):
        super().__init__()
        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 2, 14, 2)
        outer.setSpacing(6)

        frame = QFrame()
        frame.setObjectName("bubbleOut" if is_me else "bubbleIn")
        frame.setMaximumWidth(480)
        v = QVBoxLayout(frame)
        v.setContentsMargins(9, 6, 9, 5)
        v.setSpacing(2)
        if group and not is_me and sender_name:
            name = QLabel(sender_name)
            name.setObjectName("senderName")
            name.setProperty("node", str(sender_id))
            v.addWidget(name)
        v.addWidget(content_widget)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(4)
        footer.addStretch(1)
        self.ts_label = QLabel(ts)
        self.ts_label.setObjectName("meta")
        footer.addWidget(self.ts_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("tick")
        footer.addWidget(self.status_label)
        v.addLayout(footer)

        if is_me:
            outer.addStretch(1)
            outer.addWidget(frame)
        else:
            if group:
                initial = (sender_name or "?")[:1].upper()
                outer.addWidget(make_avatar(initial, sender_id, 28), 0, Qt.AlignmentFlag.AlignTop)
            outer.addWidget(frame)
            outer.addStretch(1)

    def mouseDoubleClickEvent(self, event):
        if self.on_double_click:
            self.on_double_click()
        else:
            super().mouseDoubleClickEvent(event)

    def set_status(self, state, tip=None):
        text, default_tip = self.TICKS[state]
        try:
            self.status_label.setText(text)
            self.status_label.setToolTip(tip or default_tip)
            self.status_label.setProperty("state", state)
            repolish(self.status_label)
        except RuntimeError:            # the bubble was removed with "Clear"; the message is still sent
            pass


class SystemMessage(QWidget):
    """Small centred note (start-up info, errors), like WhatsApp's system messages."""
    def __init__(self, text, error=False):
        super().__init__()
        row = QHBoxLayout(self)
        row.setContentsMargins(20, 6, 20, 6)
        label = QLabel(text)
        label.setObjectName("sysMsg")
        label.setProperty("kind", "error" if error else "info")
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setMaximumWidth(560)
        fit_label_width(label, text, 520, 12)
        label.setMinimumWidth(label.minimumWidth() + 24)          # + the pill's padding
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addStretch(1)
        row.addWidget(label)
        row.addStretch(1)


class ContactRow(QWidget):
    """Sidebar entry: avatar, name, last message preview, time and unread badge."""
    def __init__(self, name, node_id):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 14, 8)
        lay.setSpacing(12)
        self.avatar = make_avatar("👥" if node_id == 255 else name[:1].upper(), node_id, 46)
        lay.addWidget(self.avatar)
        col = QVBoxLayout()
        col.setSpacing(2)
        top = QHBoxLayout()
        self.name = QLabel(name)
        self.name.setObjectName("rowName")
        self.time = QLabel("")
        self.time.setObjectName("rowTime")
        top.addWidget(self.name, 1)
        top.addWidget(self.time)
        bottom = QHBoxLayout()
        self.preview = QLabel("")
        self.preview.setObjectName("rowPreview")
        self.badge = QLabel("")
        self.badge.setObjectName("badge")
        self.badge.setFixedHeight(20)
        self.badge.setMinimumWidth(20)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.hide()
        bottom.addWidget(self.preview, 1)
        bottom.addWidget(self.badge)
        col.addLayout(top)
        col.addLayout(bottom)
        lay.addLayout(col, 1)
        self.node_id = node_id

    def set_name(self, name):
        self.name.setText(name)
        if self.node_id != 255:
            self.avatar.setText(name[:1].upper())

    def set_preview(self, text, ts):
        text = " ".join(text.split())
        self.preview.setText(text if len(text) <= 42 else text[:41] + "…")
        self.time.setText(fmt_ts(ts) if ts else "")

    def set_unread(self, n):
        self.badge.setText(str(n))
        self.badge.setVisible(n > 0)
        self.time.setProperty("unread", "true" if n else "false")
        repolish(self.time)


class WallpaperFrame(QWidget):
    """Chat background: dark teal with a faint doodle pattern, like WhatsApp's default.
    Drop a picture at ~/Documents/data/wallpaper.png (or .jpg) to use your own instead."""

    BG = QColor('#0B141A')

    def __init__(self, custom_path_base=None, radius=0):
        super().__init__()
        self.radius = radius
        self.base = custom_path_base
        self.custom = None
        self.custom_scaled = None
        self.mode = 'default'                      # 'default' (doodles), 'plain', or 'custom' (picture)
        self.doodle = (255, 255, 255, 22)
        self.overlay = QColor(5, 12, 16, 150)
        self.overlay_widget = None                 # floating "scroll down" button
        self.tile = self._make_tile()

    def _load_custom(self):
        self.custom = None
        self.custom_scaled = None
        if self.base:
            for ext in ('.png', '.jpg', '.jpeg'):
                p = self.base + ext
                if os.path.exists(p):
                    pm = QPixmap(p)
                    if not pm.isNull():
                        self.custom = pm
                        break
        if self.custom is not None and self.width() > 0:
            self.custom_scaled = self.custom.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                                    Qt.TransformationMode.SmoothTransformation)

    def set_look(self, theme, mode):
        """theme: a THEMES entry; mode: 'default' / 'plain' / 'custom'."""
        self.BG = QColor(theme['chat_bg'])
        self.doodle = theme['doodle']
        self.overlay = QColor(*theme['overlay'])
        self.mode = mode
        self.tile = self._make_tile()
        self._load_custom()
        if self.mode == 'custom' and self.custom is None:
            self.mode = 'default'
        self.update()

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
        pen = QPen(QColor(*self.doodle))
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
        if self.overlay_widget is not None:
            self.overlay_widget.move(self.width() - self.overlay_widget.width() - 22,
                                     self.height() - self.overlay_widget.height() - 16)
            self.overlay_widget.raise_()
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
        if self.mode == 'custom' and self.custom_scaled is not None:
            x = (self.width() - self.custom_scaled.width()) // 2
            y = (self.height() - self.custom_scaled.height()) // 2
            p.drawPixmap(x, y, self.custom_scaled)
            p.fillRect(self.rect(), self.overlay)        # tone the picture down so bubbles stay readable
        else:
            p.fillRect(self.rect(), self.BG)
            if self.mode == 'default':
                p.drawTiledPixmap(self.rect(), self.tile)
        p.end()



class Job(QThread):
    """Runs a slow function (ffmpeg) off the UI thread so the window never freezes."""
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
            self._update_header()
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

        # All media lives inside the data folder:
        #   data/media/node_<X>/received/{images,audio,voice,video,files}
        #   data/media/node_<X>/sent/{images,audio,voice,video,files}
        self.media_dir = os.path.join(data_dir, 'media', f'node_{self.node_letter}')
        self.downloads_dir = os.path.join(self.media_dir, 'received')
        self.sent_dir = os.path.join(self.media_dir, 'sent')
        for base in (self.downloads_dir, self.sent_dir):
            for sub in MEDIA_SUBDIRS.values():
                os.makedirs(os.path.join(base, sub), exist_ok=True)

        self.data_dir = data_dir
        self.history_file = f'{data_dir}/history_{self.node_letter}.jsonl'
        self.status_file = f'{data_dir}/tx_status.txt'            # written by the framer
        self.identity_file = f'{data_dir}/node_identity.txt'      # written by the framer
        AUTH_KEY = load_auth_key(data_dir)
        self.key_from_file = AUTH_KEY != b'sdr-default-key'
        self.key_fp = key_fingerprint(AUTH_KEY)
        self.settings_file = os.path.join(data_dir, 'settings.json')
        self.settings = {'theme': 'dark', 'wallpaper': 'default'}
        try:
            with open(self.settings_file, encoding='utf-8') as f:
                self.settings.update(json.load(f))
        except (OSError, ValueError):
            pass
        if self.settings.get('theme') not in THEMES:
            self.settings['theme'] = 'dark'
        WORK_DIR = os.path.join(tempfile.gettempdir(), f"sdr_chat_work_{self.node_letter}")
        shutil.rmtree(WORK_DIR, ignore_errors=True)               # temp files of the previous session
        os.makedirs(WORK_DIR, exist_ok=True)
            
        # received.bin only grows; old contents are never read again. Empty it while the flow graph
        # is not running (while it runs, GNU Radio has it open, so it is just skipped as before).
        if not self._flowgraph_running():
            try:
                open(self.rx_file, 'wb').close()
            except OSError:
                pass
        self.rx_read_pos = os.path.getsize(self.rx_file) if os.path.exists(self.rx_file) else 0
        self.rx_buffer = bytearray()
        self.rx_wait_since = None
        self.rx_busy = False
        self.unread = {}
        self.outbox = []
        self.partials = {}           # (sender, file id) -> large file being received in parts
        self.completed_files = set()  # (sender, file id) of large files already received
        self.busy = False
        self.flushing = False
        self._jobs = []
        self._job_callbacks = {}
        self._next_job_id = 0
        self._last_reject_note = 0.0
        self.warned_identity = None

        self.setWindowTitle(f"SDR Chat - Node {self.node_letter}    🔑 {self.key_fp}")
        self.resize(1100, 760)
        self.setMinimumSize(820, 560)

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        main_layout = QHBoxLayout(root)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ---------------- sidebar ----------------
        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(340)
        side_l = QVBoxLayout(side)
        side_l.setContentsMargins(0, 0, 0, 0)
        side_l.setSpacing(0)
        sh = QWidget()
        sh.setObjectName("sidebarHeader")
        sh.setFixedHeight(64)
        sh_l = QHBoxLayout(sh)
        sh_l.setContentsMargins(16, 8, 16, 8)
        sh_l.setSpacing(12)
        sh_l.addWidget(make_avatar(self.node_letter, self.node_id, 40))
        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        app_title = QLabel("SDR Chat")
        app_title.setObjectName("appTitle")
        sub_row = QHBoxLayout()
        sub_row.setSpacing(8)
        my_name = self._contact_name(self.node_id)
        self.me_label = QLabel(f"Node {self.node_letter}" if my_name == f"Node {self.node_letter}"
                               else f"{my_name} · Node {self.node_letter}")
        self.me_label.setObjectName("appSub")
        self.radio_label = QLabel("")
        sub_row.addWidget(self.me_label)
        sub_row.addWidget(self.radio_label)
        sub_row.addStretch(1)
        title_col.addWidget(app_title)
        title_col.addLayout(sub_row)
        sh_l.addLayout(title_col, 1)
        side_l.addWidget(sh)

        self.sidebar = QListWidget()
        self.sidebar.setObjectName("contacts")
        self.sidebar.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.contacts = [(self.node_names.get(255, "Broadcast (All Nodes)"), 255)]
        for letter, nid in NODE_MAP.items():
            if letter != self.node_letter:
                self.contacts.append((self.node_names.get(nid, f"Node {letter}"), nid))
        self.rows = {}
        for name, nid in self.contacts:
            item = QListWidgetItem()
            item.setSizeHint(QSize(320, 72))
            self.sidebar.addItem(item)
            row = ContactRow(name, nid)
            self.sidebar.setItemWidget(item, row)
            self.rows[nid] = row
        self.sidebar.setToolTip("Double-click a contact to rename it")
        self.sidebar.itemDoubleClicked.connect(self.rename_contact)
        side_l.addWidget(self.sidebar, 1)

        # ---------------- chat area ----------------
        chat_widget = QWidget()
        chat_layout = QVBoxLayout(chat_widget)
        chat_layout.setContentsMargins(0, 0, 0, 0)
        chat_layout.setSpacing(0)

        ch = QWidget()
        ch.setObjectName("chatHeader")
        ch.setFixedHeight(64)
        ch_l = QHBoxLayout(ch)
        ch_l.setContentsMargins(16, 8, 10, 8)
        ch_l.setSpacing(12)
        self.header_avatar_box = QHBoxLayout()
        ch_l.addLayout(self.header_avatar_box)
        head_col = QVBoxLayout()
        head_col.setSpacing(0)
        self.header_label = QLabel("")
        self.header_label.setObjectName("chatTitle")
        self.header_sub = QLabel("")
        self.header_sub.setObjectName("chatSub")
        head_col.addWidget(self.header_label)
        head_col.addWidget(self.header_sub)
        ch_l.addLayout(head_col, 1)
        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setObjectName("iconBtn")
        self.settings_btn.setFixedSize(42, 42)
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.setToolTip("Settings: theme, wallpaper, clear chats")
        self.settings_btn.clicked.connect(self._open_settings)
        ch_l.addWidget(self.settings_btn)
        chat_layout.addWidget(ch)

        self.chat_stack = QStackedWidget()
        self.chat_layouts = {}
        self.scroll_areas = {}
        for name, dest_id in self.contacts:
            container = QWidget()
            container.setObjectName("chatContainer")          # (a plain "background:" rule would also hit every bubble)
            container.setStyleSheet("QWidget#chatContainer { background: transparent; }")
            layout = QVBoxLayout(container)
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            layout.setContentsMargins(0, 10, 0, 12)
            layout.setSpacing(2)
            self.chat_layouts[dest_id] = layout
            layout.addWidget(self._make_encryption_notice())
            scroll_area = QScrollArea()
            scroll_area.setWidgetResizable(True)
            scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll_area.viewport().setObjectName("chatViewport")
            scroll_area.viewport().setStyleSheet("QWidget#chatViewport { background: transparent; }")
            scroll_area.setWidget(container)
            self.scroll_areas[dest_id] = scroll_area
            self.chat_stack.addWidget(scroll_area)
            scroll_area.verticalScrollBar().valueChanged.connect(self.check_scroll_position)

        # wallpaper behind the messages (Settings > Chat wallpaper)
        self.wallpaper = WallpaperFrame(os.path.join(data_dir, 'wallpaper'))
        wp_layout = QVBoxLayout(self.wallpaper)
        wp_layout.setContentsMargins(0, 0, 0, 0)
        wp_layout.addWidget(self.chat_stack)
        chat_layout.addWidget(self.wallpaper, 1)

        # floating "new messages below" button
        self.new_msg_btn = QPushButton("⌄", self.wallpaper)
        self.new_msg_btn.setObjectName("scrollBtn")
        self.new_msg_btn.setFixedSize(40, 40)
        self.new_msg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_msg_btn.hide()
        self.new_msg_btn.clicked.connect(self.scroll_to_bottom)
        self.wallpaper.overlay_widget = self.new_msg_btn

        # ---------------- input bar ----------------
        input_widget = QWidget()
        input_widget.setObjectName("inputBar")
        input_layout = QHBoxLayout(input_widget)
        input_layout.setContentsMargins(12, 10, 12, 10)
        input_layout.setSpacing(8)
        self.attach_btn = QPushButton("＋")
        self.record_btn = QPushButton("🎙")
        self.cancel_btn = QPushButton("✖")
        for b, tip in ((self.attach_btn, "Send a picture, audio, video or file"),
                       (self.record_btn, "Record a voice note"), (self.cancel_btn, "Cancel the recording")):
            b.setObjectName("iconBtn")
            b.setFixedSize(42, 42)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setToolTip(tip)
        self.cancel_btn.setProperty("recording", True)
        self.attach_btn.clicked.connect(self.send_file)
        self.record_btn.clicked.connect(self.toggle_recording)
        self.cancel_btn.clicked.connect(self.cancel_recording)
        self.cancel_btn.hide()
        self.input_field = QLineEdit()
        self.input_field.setObjectName("msgInput")
        self.input_field.setFixedHeight(42)
        self.input_field.setPlaceholderText("Type a message")
        self.input_field.returnPressed.connect(self.send_text)
        self.send_btn = QPushButton("➤")
        self.send_btn.setObjectName("sendBtn")
        self.send_btn.setFixedSize(42, 42)
        self.send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.send_btn.setToolTip("Send")
        self.send_btn.clicked.connect(self.send_text)
        input_layout.addWidget(self.attach_btn)
        input_layout.addWidget(self.cancel_btn)
        input_layout.addWidget(self.input_field, 1)
        input_layout.addWidget(self.record_btn)
        input_layout.addWidget(self.send_btn)
        chat_layout.addWidget(input_widget)

        main_layout.addWidget(side)
        main_layout.addWidget(chat_widget, 1)

        self.sidebar.currentRowChanged.connect(self._on_chat_changed)
        self.sidebar.currentRowChanged.connect(self.chat_stack.setCurrentIndex)
        self.sidebar.currentRowChanged.connect(lambda _: self.check_scroll_position())
        self.sidebar.setCurrentRow(0)
        self._apply_theme(self.settings['theme'], save=False)
        self._update_radio_label()

        self._load_history()
        self._push_text(f"UI Ready. Assigned Node {self.node_letter}.", is_me=False, target_id=255, avatar_letter="SYS")
        if self.key_from_file:
            self._push_text(f"🔑 Key fingerprint {self.key_fp} (from key.txt). It must be the same on every node.",
                            is_me=False, target_id=255, avatar_letter="SYS")
        else:
            self._push_text(f"🔑 No key.txt: using the default key (fingerprint {self.key_fp}). "
                            f"Every node must show the same fingerprint, or messages are rejected.",
                            is_me=False, target_id=255, avatar_letter="SYS")
        problem = self._radio_problem()
        if problem:
            self._push_text(f"⚠ {problem}", is_me=False, target_id=255, avatar_letter="!")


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
        self.recorder.setQuality(QMediaRecorder.Quality.VeryHighQuality)
        self.recorder.setAudioSampleRate(16000)
        self.recorder.setAudioChannelCount(1)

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
        self.identity_timer.timeout.connect(self._update_radio_label)

    def _make_encryption_notice(self):
        """WhatsApp-style notice at the top of each chat. Stays when the chat is cleared."""
        if self.key_from_file:
            text = (f"🔒 Messages and media in this chat are encrypted with your group key (🔑 {self.key_fp}). "
                    f"Only nodes with the same key.txt can read them.")
        else:
            text = (f"🔓 Messages are encrypted with the built-in default key (🔑 {self.key_fp}), so anyone running "
                    f"this app can read them. Put the same key.txt on every node to make chats private.")
        label = QLabel(text)
        label.setObjectName("encNotice")
        label.setProperty("secure", "true" if self.key_from_file else "false")
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setMaximumWidth(460)
        label.setMinimumWidth(420)
        box = QWidget()
        box.is_notice = True
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 4, 0, 10)
        row.addStretch(1)
        row.addWidget(label)
        row.addStretch(1)
        return box

    # ---------- look: theme, wallpaper, header ----------
    def _contact_name(self, nid):
        return self.node_names.get(nid, f"Node {ID_TO_LETTER.get(nid, nid)}")

    def _save_settings(self):
        try:
            with open(self.settings_file, 'w', encoding='utf-8') as f:
                json.dump(self.settings, f, indent=2)
        except OSError:
            pass

    def _apply_theme(self, name, save=True):
        self.settings['theme'] = name
        self.setStyleSheet(build_qss(name))
        self.wallpaper.set_look(THEMES[name], self.settings.get('wallpaper', 'default'))
        self.settings['wallpaper'] = self.wallpaper.mode
        if save:
            self._save_settings()

    def _set_wallpaper(self, mode):
        self.settings['wallpaper'] = mode
        self.wallpaper.set_look(THEMES[self.settings['theme']], mode)
        self._save_settings()

    def _choose_wallpaper(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose a chat wallpaper", "",
                                              "Pictures (*.png *.jpg *.jpeg *.bmp *.webp)")
        if not path:
            return
        pm = QPixmap(path)
        if pm.isNull():
            self._error_in(self._get_selected_dest(), "That picture could not be opened.")
            return
        if pm.width() > 2560 or pm.height() > 2560:          # keep the saved copy small
            pm = pm.scaled(2560, 2560, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        base = os.path.join(self.data_dir, 'wallpaper')
        for ext in ('.jpg', '.jpeg'):
            try:
                os.remove(base + ext)
            except OSError:
                pass
        pm.save(base + '.png')
        self._set_wallpaper('custom')

    def _update_header(self):
        row = self.sidebar.currentRow()
        if not 0 <= row < len(self.contacts):
            return
        name, dest = self.contacts[row]
        self.header_label.setText(name)
        if dest == 255:
            others = ", ".join(self._contact_name(n) for n in NODE_MAP.values() if n != self.node_id)
            self.header_sub.setText(f"Group · {others}")
        else:
            self.header_sub.setText(f"Node {ID_TO_LETTER.get(dest, dest)} · ID {dest}")
        while self.header_avatar_box.count():
            w = self.header_avatar_box.takeAt(0).widget()
            if w:
                w.deleteLater()
        self.header_avatar_box.addWidget(make_avatar("👥" if dest == 255 else name[:1].upper(), dest, 40))

    def _update_radio_label(self):
        on = self._flowgraph_running()
        self.radio_label.setText("● radio on" if on else "○ radio off")
        self.radio_label.setObjectName("radioOn" if on else "radioOff")
        self.radio_label.setToolTip("The flow graph for this node is running" if on
                                    else "Start the flow graph (GNU Radio Companion) before sending")
        repolish(self.radio_label)

    def _set_preview(self, chat, text, ts, is_me, sender_id=None):
        row = self.rows.get(chat)
        if row is None:
            return
        if is_me:
            text = "You: " + text
        elif chat == 255 and sender_id in self.node_names:
            text = f"{self._contact_name(sender_id)}: " + text
        row.set_preview(text, ts or time.time())

    # ---------- settings menu (theme, wallpaper, clear) ----------
    def _open_settings(self):
        menu = QMenu(self)
        theme_menu = menu.addMenu("🎨   Theme")
        for key, label in (('dark', 'Dark'), ('light', 'Light')):
            act = theme_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(self.settings['theme'] == key)
            act.triggered.connect(lambda _=False, k=key: self._apply_theme(k))
        wp = menu.addMenu("🖼   Chat wallpaper")
        act = wp.addAction("Choose picture…")
        act.triggered.connect(self._choose_wallpaper)
        wp.addSeparator()
        for key, label in (('default', 'Default pattern'), ('plain', 'Plain colour'), ('custom', 'My picture')):
            act = wp.addAction(label)
            act.setCheckable(True)
            act.setChecked(self.wallpaper.mode == key)
            if key == 'custom' and self.wallpaper.custom is None:
                act.setEnabled(False)
            act.triggered.connect(lambda _=False, k=key: self._set_wallpaper(k))
        menu.addSeparator()
        act = menu.addAction("🗑   Clear this chat…")
        act.triggered.connect(lambda: self._confirm_clear(False))
        act = menu.addAction("🗑   Clear all chats…")
        act.triggered.connect(lambda: self._confirm_clear(True))
        menu.addSeparator()
        info = menu.addAction(f"🔑   Key fingerprint {self.key_fp}" + ("" if self.key_from_file else " (default key)"))
        info.setEnabled(False)
        menu.exec(self.settings_btn.mapToGlobal(QPoint(self.settings_btn.width() - 260, self.settings_btn.height())))

    def clear_chats(self):
        self._confirm_clear(False)

    def _confirm_clear(self, all_chats):
        row = self.sidebar.currentRow()
        name, dest = self.contacts[row]
        what = "all chats" if all_chats else f"\u201c{name}\u201d"
        box = QMessageBox(self)
        box.setWindowTitle("Clear messages")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"Clear the messages in {what}?")
        box.setInformativeText("They are removed from this window and from the saved chat history. "
                               "Pictures, voice notes and other files stay in the media folder.")
        ok = box.addButton("Clear", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is ok:
            self._clear_chats(set(self.chat_layouts) if all_chats else {dest})

    def _clear_chats(self, chats):
        for cid in chats:
            layout = self.chat_layouts[cid]
            for i in reversed(range(layout.count())):
                w = layout.itemAt(i).widget()
                if w is None or getattr(w, 'is_notice', False):
                    continue
                layout.takeAt(i)
                w.deleteLater()
            if self.unread.pop(cid, 0):
                self._refresh_sidebar_item(cid)
            if cid in self.rows:
                self.rows[cid].set_preview("", None)
        try:                                            # drop those chats from the saved history too
            with open(self.history_file, encoding='utf-8') as f:
                lines = f.readlines()
            keep = []
            for line in lines:
                try:
                    if json.loads(line).get('chat') in chats:
                        continue
                except ValueError:
                    pass
                keep.append(line)
            tmp = self.history_file + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                f.writelines(keep)
            os.replace(tmp, self.history_file)
        except OSError:
            pass
        self.new_msg_btn.hide()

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
    
        

    def _push_widget(self, widget, is_me, target_id=None, avatar_letter="", ts=None, preview=None):
        if target_id is None:
            target_id = self._get_selected_dest()
        if target_id not in self.chat_layouts:
            target_id = 255

        # Check if user is currently at the bottom BEFORE adding the new message
        sb = self.scroll_areas[target_id].verticalScrollBar()
        is_at_bottom = (sb.value() >= sb.maximum() - 25) or (sb.maximum() == 0)

        if avatar_letter in ("SYS", "!"):              # start-up info and errors: centred note
            text = widget.text() if isinstance(widget, QLabel) else ""
            widget.deleteLater()
            item = SystemMessage(text, error=(avatar_letter == "!"))
        else:
            sender_id = self.node_id if is_me else NODE_MAP.get(avatar_letter)
            name = self._contact_name(sender_id) if sender_id else (avatar_letter or "?")
            item = ChatBubble(widget, is_me, fmt_ts(ts if ts else time.time()),
                              group=(target_id == 255), sender_id=sender_id, sender_name=name)
            if preview:
                self._set_preview(target_id, preview, ts, is_me, sender_id)
        self.chat_layouts[target_id].addWidget(item)

        # The scroll position can only be calculated after the layout has grown, so wait a moment.
        def update_scroll():
            if is_me or is_at_bottom:
                sb.setValue(sb.maximum())
                if target_id == self._get_selected_dest():
                    self.new_msg_btn.hide()
            elif target_id == self._get_selected_dest():
                self.new_msg_btn.show()
                self.new_msg_btn.raise_()

        QTimer.singleShot(30, update_scroll)
        return item

    def _push_text(self, text, is_me, target_id=None, avatar_letter="", ts=None):
        label = QLabel(text)
        label.setObjectName("msgText")
        label.setWordWrap(True)
        fit_label_width(label, text, 440)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)   # text can be copied
        return self._push_widget(label, is_me, target_id, avatar_letter, ts, preview=text)

    def _push_image(self, path, is_me, target_id=None, avatar_letter="", ts=None):
        pix = QPixmap(path)
        if pix.isNull():
            return self._push_text(f"🖼 {os.path.basename(path)} (the picture could not be opened)",
                                   is_me, target_id, avatar_letter, ts)
        label = QLabel()
        label.setObjectName("msgImage")
        label.setPixmap(pix.scaledToWidth(min(320, pix.width()), Qt.TransformationMode.SmoothTransformation))
        return self._push_widget(label, is_me, target_id, avatar_letter, ts, preview="📷 Photo")

    def _push_audio(self, path, is_me, target_id=None, avatar_letter="", ts=None):
        w = AudioPlayerWidget(path)
        return self._push_widget(w, is_me, target_id, avatar_letter, ts,
                                 preview="🎤 Voice note" if w.is_voice else "🎵 Audio")

    def _push_video(self, path, is_me, target_id=None, avatar_letter="", ts=None):
        return self._push_widget(VideoPlayerWidget(path), is_me, target_id, avatar_letter, ts, preview="🎬 Video")

    def _show_item(self, kind, value, is_me, chat, sender, ts=None):
        if kind == 'text':
            return self._push_text(value, is_me, chat, sender, ts)
        if kind == 'image':
            return self._push_image(value, is_me, chat, sender, ts)
        if kind == 'audio':
            return self._push_audio(value, is_me, chat, sender, ts)
        if kind == 'video':
            return self._push_video(value, is_me, chat, sender, ts)
        return self._push_text(f"📄 {os.path.basename(value)}", is_me, chat, sender, ts)

    def _error_in(self, dest_id, text):
        self._push_text(text, is_me=False, target_id=dest_id, avatar_letter="!")

    # ---------- unread markers in the sidebar ----------
    def _on_chat_changed(self, row):
        if 0 <= row < len(self.contacts):
            name, dest_id = self.contacts[row]
            self._update_header()
            if self.unread.pop(dest_id, 0):
                self._refresh_sidebar_item(dest_id)

    def _refresh_sidebar_item(self, dest_id):
        for i, (name, did) in enumerate(self.contacts):
            if did == dest_id and did in self.rows:
                self.rows[did].set_name(name)
                self.rows[did].set_unread(self.unread.get(dest_id, 0))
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
            dst = os.path.join(self.sent_dir, MEDIA_SUBDIRS[media_kind(path)], os.path.basename(path))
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

    def _queue_outgoing(self, blob, dest_id, bubble, group=None, part=0):
        if group is None or part == 0:
            bubble.set_status('pending')
        item = {'blob': blob, 'dest': dest_id, 'bubble': bubble, 'group': group, 'part': part,
                'state': 'queued', 'token': 0, 'since': 0.0, 'seen': False, 'seen_at': 0.0}
        pos = len(self.outbox)
        if group is None:
            # a text or small file does not wait behind every part of a large file:
            # it goes right after the part that is on air now
            for i in range(1, len(self.outbox)):
                if self.outbox[i].get('group') is not None and self.outbox[i]['state'] == 'queued':
                    pos = i
                    break
        self.outbox.insert(pos, item)
        self._pump_outbox()

    def _read_status(self):
        """(state, seq, token, acked, need) from the framer's status file, or None.
        acked / need are sets of node ids (v7 flow graphs), or None with older flow graphs."""
        try:
            with open(self.status_file) as f:
                parts = f.read().split()
            acked = need = None
            for p in parts[3:]:
                key, _, val = p.partition('=')
                ids = set() if val in ('', '-') else {int(x) for x in val.split(',')}
                if key == 'acked':
                    acked = ids
                elif key == 'need':
                    need = ids
            return parts[0], int(parts[1]), int(parts[2]), acked, need
        except Exception:
            return None

    def _names(self, ids):
        return ", ".join(self.node_names.get(i, f"Node {ID_TO_LETTER.get(i, i)}") for i in sorted(ids))

    def _mark_failed(self, item, tip=None):
        g = item.get('group')
        if g is not None:
            # the rest of this file is not sent; double-click sends it again from the part that failed
            self.outbox = [it for it in self.outbox if it.get('group') is not g]
            tip = tip or (f"Not sent: part {item['part'] + 1} of {g['total']} was not picked up by the radio. "
                          "Double-click the message to send the rest again.")
        item['bubble'].set_status('failed', tip)
        item['bubble'].on_double_click = lambda: self._resend(item)

    def _resend(self, item):
        """Double-click on a ✗ message: queue the same message again (a large file: from the failed part on)."""
        if not self._check_radio(item['dest']):
            return
        item['bubble'].on_double_click = None
        g = item.get('group')
        if g is None:
            self._queue_outgoing(item['blob'], item['dest'], item['bubble'])
            return
        item['bubble'].set_status('pending', f"Waiting to send parts {item['part'] + 1}-{g['total']}")
        for k in range(item['part'], g['total']):
            self._queue_outgoing(g['blobs'][k], item['dest'], item['bubble'], g, k)

    def _show_progress(self, cur, state, tip=None):
        """Ticks while a message is on air. A large file shows which part is going."""
        g = cur.get('group')
        if g is not None:
            tip = f"Sending part {cur['part'] + 1} of {g['total']}" + (f" - {tip}" if tip else "")
        cur['bubble'].set_status(state, tip)

    def _finish(self, cur, state, tip=None):
        """A message is done (delivered, or sent without full confirmation). Next one goes on air."""
        g = cur.get('group')
        if g is None:
            cur['bubble'].set_status(state, tip)
        else:
            g['done'] += 1
            if state != 'delivered':
                g['unconfirmed'] += 1
            if g['done'] < g['total']:
                cur['bubble'].set_status('sent', f"{g['done']} of {g['total']} parts sent")
            elif g['unconfirmed'] == 0:
                cur['bubble'].set_status('delivered', f"All {g['total']} parts delivered"
                                         + (f" ({tip})" if tip else ""))
            else:
                cur['bubble'].set_status('sent', f"All {g['total']} parts sent; "
                                         f"{g['unconfirmed']} of them without full delivery confirmation")
        self.outbox.pop(0)
        return self._pump_outbox()

    def _pump_outbox(self):
        """message.bin holds ONE message, so the next one is only written when the radio is done with this one.
        Ticks:  🕓 queued / waiting for the radio   ✓ the radio picked it up   ✓✓ delivered   ✗ not sent"""
        if not self.outbox:
            return
        cur = self.outbox[0]
        now = time.time()
        if cur['state'] == 'queued':
            try:
                self._write_tx(cur['blob'])
                cur['token'] = os.stat(self.tx_file).st_mtime_ns
            except Exception as e:
                self.outbox.pop(0)
                self._mark_failed(cur, f"Not sent: {e}. Double-click the message to send it again.")
                self._error_in(cur['dest'], f"System Error: {e}")
                return self._pump_outbox()
            cur['state'] = 'sending'
            cur['since'] = now
            return

        status = self._read_status()
        if status and status[2] == cur['token']:
            state, _, _, acked, need = status
            if not cur['seen']:
                cur['seen'] = True
                cur['seen_at'] = now
                self._show_progress(cur, 'sent')
            if state == 'SENDING' and acked and cur['dest'] == 255:       # broadcast progress (v7 flow graph)
                waiting = (need or set()) - acked
                self._show_progress(cur, 'sent', f"Delivered so far to {self._names(acked)}"
                                    + (f"; waiting for {self._names(waiting)}" if waiting else ""))
            if state == 'DELIVERED':
                tip = (f"Delivered to {self._names(acked)} (every node that is switched on)"
                       if cur['dest'] == 255 and acked else None)
                return self._finish(cur, 'delivered', tip)
            if state == 'FAILED':                      # framer gave up on a broadcast
                if need is not None and not need and not acked:
                    tip = "Sent, but no other node is switched on"
                elif acked:
                    tip = f"Sent. Confirmed by {self._names(acked)} only"
                else:
                    tip = "Sent, but not every node confirmed it"
                return self._finish(cur, 'sent', tip)
        waited = now - cur['since']
        if not cur['seen'] and waited > LOAD_TIMEOUT:
            self.outbox.pop(0)
            self._mark_failed(cur)
            return self._pump_outbox()
        # A broadcast waits for an ACK from every node; a switched-off node never sends one. Once the
        # broadcast has been on air for a while, the next queued message no longer waits for it.
        # (Not for the parts of a large file: a missed part would spoil the whole file.)
        if (cur['dest'] == 255 and cur['seen'] and len(self.outbox) > 1 and cur.get('group') is None
                and now - cur['seen_at'] > BCAST_RELEASE_SECONDS):
            return self._finish(cur, 'sent', "Sent; not every node had confirmed it when the next message went out")
        if waited > (PART_TIMEOUT if cur.get('group') is not None else OUTBOX_TIMEOUT):
            return self._finish(cur, 'sent', "Sent, but no delivery confirmation arrived")

    def _send_media(self, path, dest_id, note=""):
        ext = os.path.splitext(path)[1].lower()
        try:
            blob = pack_file(path, dest_id, self.node_id)
            blobs = None
            if len(blob) > MAX_BLOB:                       # too big for one radio message: send it in parts
                size = os.path.getsize(path)
                total = math.ceil(size / PART_DATA)
                if total > MAX_PARTS:
                    raise ValueError(f"the file is {size / 1e6:.1f} MB; the most the radio can send is "
                                     f"{PART_DATA * MAX_PARTS / 1e6:.0f} MB")
                with open(path, 'rb') as f:
                    data = f.read()
                file_id = os.urandom(4)
                name = os.path.basename(path)
                blobs = [pack_part(file_id, k, total, name, data[k * PART_DATA:(k + 1) * PART_DATA],
                                   dest_id, self.node_id) for k in range(total)]
                for b in blobs:
                    self._check_size(b)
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
        if bubble is None:
            return
        if blobs is None:
            self._queue_outgoing(blob, dest_id, bubble)
            return
        self._error_in(dest_id, f"ℹ Large file ({os.path.getsize(path) / 1e6:.2f} MB): it is sent in "
                                f"{len(blobs)} parts and takes roughly {fmt_duration(len(blobs) * SECONDS_PER_PART)}. "
                                "Texts you send meanwhile go in between the parts.")
        group = {'total': len(blobs), 'blobs': blobs, 'done': 0, 'unconfirmed': 0}
        for k, b in enumerate(blobs):
            self._queue_outgoing(b, dest_id, bubble, group, k)

    def send_text(self):
        text = self.input_field.text().strip()
        if not text: return
        dest_id = self._get_selected_dest()
        if not self._check_radio(dest_id):              # the text stays in the box
            return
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
        if not self._check_radio(self._get_selected_dest()):
            return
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
            self.input_field.setPlaceholderText(text if busy else "Type a message")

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
        self.record_btn.setProperty("recording", False)
        repolish(self.record_btn)
        self.cancel_btn.hide()
        self.input_field.setPlaceholderText("Type a message")
        self.input_field.setEnabled(True)

    def _voice_error(self, text):
        self._error_in(self.voice_dest, text)

    def _release_mic(self):
        # disconnect the microphone so the system-tray mic icon disappears
        self.capture_session.setAudioInput(None)
        if self.audio_input:
            self.audio_input.deleteLater()
            self.audio_input = None

    def _internal_mic_source(self):
        """Ask PulseAudio/PipeWire for the laptop's built-in microphone and switch the input port to it,
        so a plugged-in aux/headset/line-in jack is not used. Returns the source name, or None."""
        if shutil.which('pactl') is None:
            return None
        try:
            env = dict(os.environ, LC_ALL='C')
            out = subprocess.run(['pactl', 'list', 'sources'], capture_output=True, text=True,
                                 timeout=3, env=env).stdout
        except Exception:
            return None
        best = None                                   # (score, source name, port name)
        for block in re.split(r'\n(?=Source #)', out):
            m = re.search(r'^\s*Name:\s*(\S+)', block, re.M)
            if not m or m.group(1).endswith('.monitor'):
                continue
            name = m.group(1)
            if re.search(r'bluez|usb|hdmi', name, re.I):
                continue
            ports = re.findall(r'^\t\t(\S+): (.*?) \(', block, re.M)   # (port name, description)
            for pname, pdesc in ports:
                t = (pname + ' ' + pdesc).lower()
                if re.search(r'headset|headphone|line|aux|external|front|rear', t):
                    continue
                if re.search(r'internal|built-?in|dmic|digital', t):
                    score = 3
                elif pdesc.strip().lower() == 'microphone':
                    score = 2
                else:
                    continue
                if best is None or score > best[0]:
                    best = (score, name, pname)
        if best is None:
            return None
        _, name, pname = best
        try:
            subprocess.run(['pactl', 'set-source-port', name, pname], timeout=3, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(['pactl', 'set-default-source', name], timeout=3, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        return name

    def _pick_mic(self):
        """The laptop's built-in microphone (never the aux/headset jack), unless
        ~/Documents/data/mic.txt names another one (part of its name is enough)."""
        devices = QMediaDevices.audioInputs()
        wanted = ""
        try:
            with open(f'{self.data_dir}/mic.txt') as f:
                wanted = f.read().strip().lower()
        except OSError:
            pass
        if wanted:
            for dev in devices:
                if wanted in dev.description().lower():
                    return dev
        # 1. system query: make the internal mic the active port and use that source
        src = self._internal_mic_source()
        if src:
            for dev in devices:
                if bytes(dev.id()).decode('utf-8', 'ignore') == src:
                    return dev
        # 2. fall back to the device names
        bad = re.compile(r'headset|headphone|line|aux|usb|bluetooth|bluez|hdmi|monitor|external|front|rear', re.I)
        good = re.compile(r'internal|built-?in|dmic|digital|microphone', re.I)
        scored = []
        for dev in devices:
            text = dev.description() + ' ' + bytes(dev.id()).decode('utf-8', 'ignore')
            if bad.search(text):
                continue
            scored.append((2 if re.search(r'internal|built-?in|dmic|digital', text, re.I)
                           else 1 if good.search(text) else 0, dev))
        if scored:
            scored.sort(key=lambda x: -x[0])
            return scored[0][1]
        return QMediaDevices.defaultAudioInput()

    def toggle_recording(self):
        if not self.is_recording:
            if not self._check_radio(self._get_selected_dest()):
                return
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
            self.record_btn.setProperty("recording", True)
            repolish(self.record_btn)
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
        self._run_job(compress_voice_wav, (path,), lambda res, err: self._voice_ready(res, err, dest_id))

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
            if self.partials:
                self._drop_stalled_parts()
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
                                "(different key.txt, an older app version, or a faked sender). "
                                f"This node's key fingerprint is 🔑 {self.key_fp}: compare it with the other nodes.")

    def _handle_message(self, body):
        kind = body[4:5]
        dest_id = body[5]
        src_id = body[6]
        payload = body[11:]
        if kind in (ENC_TEXT, ENC_FILE, ENC_PART):     # signature already checked: now decrypt
            payload = decrypt_payload(payload)
            kind = kind.upper()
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
            name = payload[1:1 + nl].decode('utf-8', errors='replace')
            self._save_incoming(name, payload[1 + nl:], target_chat_id, sender_letter)
        elif kind == b'P':
            if not self._handle_part(payload, src_id, target_chat_id, sender_letter):
                return                                   # file not complete yet
        else:
            return
        if target_chat_id != self._get_selected_dest():
            self._mark_unread(target_chat_id)

    def _save_incoming(self, name, data, chat, sender_letter):
        name = safe_filename(name)
        folder = os.path.join(self.downloads_dir, MEDIA_SUBDIRS[media_kind(name)])
        base, ext = os.path.splitext(os.path.join(folder, name))
        dest = base + ext
        n = 1
        while os.path.exists(dest):
            dest = f"{base}_{n}{ext}"
            n += 1
        if os.path.dirname(os.path.realpath(dest)) != os.path.realpath(folder):
            raise ValueError("unsafe file name rejected")
        with open(dest, 'wb') as f:
            f.write(data)
        ek = ext.lower()
        kind_name = ('image' if ek in IMAGE_EXT else 'audio' if ek in AUDIO_EXT
                     else 'video' if ek in VIDEO_EXT else 'file')
        self._show_item(kind_name, dest, False, chat, sender_letter)
        self._log_history(chat, False, kind_name, dest, sender_letter)

    def _handle_part(self, payload, src_id, chat, sender_letter):
        """One part of a large file. Returns True when this part completed the file."""
        if len(payload) < 7:
            raise ValueError("damaged file part")
        file_id, idx, total, nl = payload[:4], payload[4], payload[5], payload[6]
        if total == 0 or idx >= total:
            raise ValueError("damaged file part")
        key = (src_id, file_id)
        if key in self.completed_files:                  # a part sent again after the file was complete
            return False
        name = payload[7:7 + nl].decode('utf-8', errors='replace')
        data = payload[7 + nl:]
        p = self.partials.get(key)
        if p is None:
            icon = {'audio': '🎵', 'video': '🎬', 'image': '🖼'}.get(media_kind(name), '📄')
            label = QLabel()
            label.setObjectName("msgText")
            label.setWordWrap(True)
            p = self.partials[key] = {'total': total, 'name': name, 'parts': {}, 'chat': chat,
                                      'icon': icon, 'label': label, 'sender': sender_letter}
            self._update_part_label(p)
            p['bubble'] = self._push_widget(label, False, chat, sender_letter,
                                            preview=f"{icon} Receiving {name}...")
        p['last'] = time.time()
        if idx in p['parts']:
            return False
        p['parts'][idx] = data
        if len(p['parts']) < p['total']:
            self._update_part_label(p)
            return False
        del self.partials[key]
        self.completed_files.add(key)
        try:
            p['bubble'].deleteLater()
        except RuntimeError:
            pass
        self._save_incoming(p['name'], b''.join(p['parts'][k] for k in range(p['total'])), chat, sender_letter)
        return True

    def _update_part_label(self, p):
        got, total = len(p['parts']), p['total']
        bar = '▰' * round(10 * got / total) + '▱' * (10 - round(10 * got / total))
        text = f"{p['icon']} Receiving {p['name']}\n{bar}  {got} of {total} parts"
        p['label'].setText(text)
        fit_label_width(p['label'], text, 440)

    def _drop_stalled_parts(self):
        now = time.time()
        for key, p in list(self.partials.items()):
            if now - p.get('last', now) > PART_STALL_SECONDS:
                del self.partials[key]
                p['label'].setText(f"⚠ {p['name']} did not arrive completely "
                                   f"({len(p['parts'])} of {p['total']} parts). Ask for it to be sent again.")

    # ---------- is the radio (flow graph) running as this node? ----------
    def _read_identity(self):
        try:
            with open(self.identity_file) as f:
                node_id, slot, pid = (int(x) for x in f.read().split()[:3])
            return node_id, pid
        except Exception:
            return None

    def _flowgraph_running(self):
        ident = self._read_identity()
        return ident is not None and pid_alive(ident[1])

    def _radio_problem(self):
        """None when the flow graph is running as this node, otherwise a sentence saying what is wrong."""
        ident = self._read_identity()
        if ident is None or not pid_alive(ident[1]):
            return "The radio is not running: start the flow graph first, then send again."
        if ident[0] != self.node_id:
            return (f"Wrong node: the running flow graph is ID {ident[0]}, but this app is Node "
                    f"{self.node_letter} (ID {self.node_id}). Fix one of them before sending.")
        return None

    def _check_radio(self, dest_id):
        problem = self._radio_problem()
        if problem:
            self._error_in(dest_id, f"⚠ Not sent. {problem}")
            return False
        return True

    # ---------- wrong-node warning ----------
    def _check_identity(self):
        """The framer writes node_identity.txt: 'node_id slot pid'. Warn when it is not this app's node."""
        try:
            with open(self.identity_file) as f:
                node_id, slot, pid = (int(x) for x in f.read().split()[:3])
        except Exception:
            return
        if not pid_alive(pid):                          # that flowgraph is not running any more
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
