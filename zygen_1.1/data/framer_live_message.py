import numpy as np
import pmt
from gnuradio import gr
import os
import math
import time
import threading
from collections import deque

BROADCAST_ID = 255


class blk(gr.basic_block):
    """Live Message Framer (TX) - 4-node TDMA.

    Parameters
      file_path         file the chat app writes (message.bin)
      chunk_size        payload bytes per frame, 1..255
      node_id           this node's ID (A=10, B=11, C=12, D=13)
      dest_id           FALLBACK destination, only used when the file is not a
                        chat-app envelope (b'SDRC'...). Normally irrelevant:
                        the chat app puts the real destination in the file.
      node_slot         -1 = automatic (node_id - base_id), or 0..num_slots-1
      num_slots         slots in one TDMA cycle (4)
      slot_duration     seconds per slot
      guard             seconds of silence at each end of a slot
      base_id           lowest node ID in the network (10)
      num_nodes         nodes in the network (4). A broadcast waits for an ACK
                        from every one of them except this node.
      bcast_max_cycles  give up on an un-ACKed broadcast after this many of
                        our own slots (0 = never give up)

    Only this node's slot ever produces output; outside it the block emits
    nothing. Needs NTP-synced clocks on all laptops.
    """

    PREAMBLE = bytes([83, 89, 78, 67])
    WARMUP = bytes([0xAA, 0xAA, 0xAA, 0xAA])
    MAX_ACK_QUEUE = 32

    def __init__(self, file_path='/home/thisarahettige/Documents/data/message.bin',
                 chunk_size=255, node_id=10, dest_id=255,
                 node_slot=-1, num_slots=4, slot_duration=1.0, guard=0.05,
                 base_id=10, num_nodes=4, bcast_max_cycles=15):
        gr.basic_block.__init__(
            self,
            name='Live Message Framer',
            in_sig=[],
            out_sig=[np.uint8],
        )
        self.message_port_register_in(pmt.intern("send_ack"))
        self.set_msg_handler(pmt.intern("send_ack"), self.generate_ack_frame)

        self.message_port_register_in(pmt.intern("rx_ack"))
        self.set_msg_handler(pmt.intern("rx_ack"), self.handle_received_ack)

        self.file_path = file_path
        self.chunk_size = int(chunk_size)
        self.node_id = int(node_id)
        self.dest_id = int(dest_id)
        self.base_id = int(base_id)
        self.num_nodes = int(num_nodes)
        self.num_slots = int(num_slots)
        self.slot_duration = float(slot_duration)
        self.guard = float(guard)
        self.bcast_max_cycles = int(bcast_max_cycles)

        assert 1 <= self.chunk_size <= 255, "chunk_size must be 1..255 (length field is one byte)"
        assert 0 <= self.dest_id <= 255, "dest_id must be 0..255"
        assert self.num_slots >= 1, "num_slots must be >= 1"
        assert 1 <= self.num_nodes <= self.num_slots, \
            "num_nodes cannot exceed num_slots (every node needs its own slot)"
        assert self.base_id <= self.node_id < self.base_id + self.num_nodes, \
            "node_id must be within base_id .. base_id+num_nodes-1"
        assert 2 * self.guard < self.slot_duration, "guard too large for slot_duration"

        node_slot = int(node_slot)
        if node_slot < 0:
            node_slot = (self.node_id - self.base_id) % self.num_slots
        assert 0 <= node_slot < self.num_slots, "node_slot must be -1 or 0..num_slots-1"
        self.node_slot = node_slot

        self.peers = set(range(self.base_id, self.base_id + self.num_nodes)) - {self.node_id}

        # State shared with the message-handler threads (guarded by the lock)
        self._state_lock = threading.Lock()
        self.seq_num = os.urandom(1)[0]   # random start: a restarted node is not mistaken for a duplicate
        self.last_content = None
        self.last_mtime = 0.0
        self.is_acked = True              # True = nothing to send (idle)
        self.cur_dest = self.dest_id
        self.pending_acks = set()
        self.tx_cycles = 0
        self.drop_frames = False
        self.ack_pending = deque()        # whole ACK frames waiting for our slot

        # Touched only by general_work
        self.cur = bytearray()            # frame currently being emitted
        self.frames = deque()             # queued data frames
        self.was_my_turn = False
        self.byte_rate = 125000.0   # samp_rate / (sps*4): 1 byte = 4 QPSK symbols = 16 samples
        self.lead = 2048            # bytes allowed ahead of real time (~16 ms)
        self.slot_t0 = 0.0
        self.sent = 0

        # Progress report for the chat app (tx_status.txt) and who-am-I file (node_identity.txt)
        self.cur_token = 0
        folder = os.path.dirname(self.file_path) or '.'
        self.status_path = os.path.join(folder, 'tx_status.txt')
        self.identity_path = os.path.join(folder, 'node_identity.txt')
        self._write_identity()

        print(f"[TX] Node {self.node_id}: slot {self.node_slot} of {self.num_slots}, "
              f"slot {self.slot_duration:g}s, guard {self.guard:g}s, "
              f"cycle {self.num_slots * self.slot_duration:g}s, peers {sorted(self.peers)}")

    # ---------- reports for the chat app ----------
    def _write_file_atomic(self, path, text):
        try:
            tmp = path + '.tmp'
            with open(tmp, 'w') as f:
                f.write(text)
            os.replace(tmp, path)
        except Exception:
            pass

    def _write_identity(self):
        self._write_file_atomic(self.identity_path, f"{self.node_id} {self.node_slot} {os.getpid()}\n")

    def _write_status(self, state, seq, token):
        # state: SENDING / DELIVERED / FAILED; token identifies the message file version the app wrote
        self._write_file_atomic(self.status_path, f"{state} {seq} {token}\n")

    # ---------- TDD gate ----------
    def _my_turn(self, now):
        fp = self.num_slots * self.slot_duration
        pos = now % fp
        start = self.node_slot * self.slot_duration + self.guard
        end = (self.node_slot + 1) * self.slot_duration - self.guard
        return start <= pos < end

    # ---------- ACK handling ----------
    @staticmethod
    def _parse_pair(msg, default_src):
        # New deframer sends (node, seq); a bare seq is still accepted.
        if pmt.is_pair(msg):
            return pmt.to_long(pmt.car(msg)), pmt.to_long(pmt.cdr(msg))
        return default_src, pmt.to_long(msg)

    def handle_received_ack(self, msg):
        """A peer ACKed something we sent."""
        try:
            src, ack_seq = self._parse_pair(msg, self.cur_dest)
            done = False
            with self._state_lock:
                if self.is_acked or ack_seq != self.seq_num:
                    return
                self.pending_acks.discard(src)
                if not self.pending_acks:
                    self.is_acked = True
                    self.drop_frames = True   # general_work drops stale frames itself
                    done = True
            if done:
                print(f"[TX] Seq {ack_seq} acknowledged by all required nodes.")
                self._write_status("DELIVERED", ack_seq, self.cur_token)
        except Exception:
            pass

    def generate_ack_frame(self, msg):
        """We received a data frame from `ack_dest`: queue an ACK for it."""
        try:
            ack_dest, ack_seq = self._parse_pair(msg, self.dest_id)
            header = bytes([0x02, self.node_id, ack_dest, ack_seq, 0, 0, 0])
            frame = self.WARMUP + self.PREAMBLE + header + bytes([self.crc8(header)])
            with self._state_lock:
                if frame not in self.ack_pending:
                    self.ack_pending.append(frame)
                while len(self.ack_pending) > self.MAX_ACK_QUEUE:
                    self.ack_pending.popleft()
        except Exception:
            pass

    @staticmethod
    def crc8(data):
        crc = 0
        for byte in data:
            crc ^= byte
            for _ in range(8):
                if crc & 0x80:
                    crc = ((crc << 1) ^ 0x07) & 0xFF
                else:
                    crc = (crc << 1) & 0xFF
        return crc

    @staticmethod
    def _dest_from_envelope(content, default):
        # Chat envelope: b'SDRC'(4) + type(1) + dest(1) + len(4) + payload
        if len(content) >= 10 and content[:4] == b'SDRC':
            return content[5]
        return default

    # ---------- message loading ----------
    def _load_and_queue_next_cycle(self):
        try:
            st = os.stat(self.file_path)
            current_mtime = st.st_mtime
            token = st.st_mtime_ns
            with open(self.file_path, 'rb') as f:
                content = f.read(255 * self.chunk_size)
        except Exception:
            content = b''
            current_mtime = 0.0
            token = 0

        new_msg = False
        with self._state_lock:
            if content != self.last_content or current_mtime != self.last_mtime:
                self.last_content = content
                self.last_mtime = current_mtime
                if content:
                    self.seq_num = (self.seq_num + 1) % 256
                    self.cur_dest = self._dest_from_envelope(content, self.dest_id)
                    if self.cur_dest == BROADCAST_ID:
                        self.pending_acks = set(self.peers)
                    else:
                        self.pending_acks = {self.cur_dest}
                    self.is_acked = False
                    self.drop_frames = False
                    self.tx_cycles = 0
                    self.cur_token = token
                    new_msg = True
                else:
                    # missing/empty file: nothing to send, just idle
                    self.pending_acks = set()
                    self.is_acked = True
                    self.drop_frames = True
            idle = self.is_acked
            seq = self.seq_num
            dest = self.cur_dest

        if new_msg:
            kind = "BROADCAST" if dest == BROADCAST_ID else f"to node {dest}"
            print(f"[TX] Loaded new file. Started transmitting Seq: {seq} ({kind})")
            self._write_status("SENDING", seq, token)

        if idle:
            self.frames.append(b'\xAA' * self.chunk_size)   # idle filler keeps the link warm
            return

        content_len = len(content)
        total_chunks = max(1, math.ceil(content_len / self.chunk_size))
        for idx in range(min(total_chunks, 255)):
            chunk = content[idx * self.chunk_size:(idx + 1) * self.chunk_size]
            header = bytes([0x01, self.node_id, dest, seq, idx, total_chunks, len(chunk)])
            crc = self.crc8(header + chunk)
            self.frames.append(self.WARMUP + self.PREAMBLE + header + chunk + bytes([crc]))

    def _on_slot_start(self):
        gave_up = None
        with self._state_lock:
            if self.is_acked:
                return
            self.tx_cycles += 1
            if (self.cur_dest == BROADCAST_ID and self.bcast_max_cycles > 0
                    and self.tx_cycles > self.bcast_max_cycles):
                gave_up = (self.seq_num, sorted(self.pending_acks))
                self.pending_acks = set()
                self.is_acked = True
                self.drop_frames = True
        if gave_up:
            print(f"[TX] Broadcast Seq {gave_up[0]}: giving up, no ACK from nodes {gave_up[1]}")
            self._write_status("FAILED", gave_up[0], self.cur_token)

    def _next_frame(self):
        """Next whole frame to send: ACKs first, then data. None if nothing queued."""
        with self._state_lock:
            drop = self.drop_frames
            self.drop_frames = False
            ack = self.ack_pending.popleft() if self.ack_pending else None
        if drop:
            self.frames.clear()
        if ack is not None:
            return ack
        if self.frames:
            return self.frames.popleft()
        return None

    # ---------- main loop ----------
    def general_work(self, input_items, output_items):
        out = output_items[0]
        max_out = len(out)
        now = time.time()   # wall clock: all laptops must be NTP-synced

        if not self._my_turn(now):
            if self.was_my_turn:
                # Falling edge: drop unsent data and any half-sent frame.
                # Queued ACKs are kept for our next slot.
                self.frames.clear()
                self.cur.clear()
                self.was_my_turn = False
            time.sleep(0.001)
            return 0   # genuinely silent

        if not self.was_my_turn:
            self.was_my_turn = True
            self._on_slot_start()
            self.slot_t0 = now
            self.sent = 0

        # Pace output to real time so the buffers downstream never hold more
        # than ~lead bytes: air time then ends with the slot.
        budget = int((now - self.slot_t0) * self.byte_rate) + self.lead - self.sent
        if budget <= 0:
            time.sleep(0.001)
            return 0
        max_out = min(max_out, budget)

        n = 0
        loaded = False
        while n < max_out:
            if not self.cur:
                frame = self._next_frame()
                if frame is None:
                    if loaded:
                        break
                    self._load_and_queue_next_cycle()
                    loaded = True
                    continue
                self.cur.extend(frame)
            take = min(max_out - n, len(self.cur))
            out[n:n + take] = np.frombuffer(bytes(self.cur[:take]), dtype=np.uint8)
            del self.cur[:take]
            n += take

        self.sent += n
        return n
