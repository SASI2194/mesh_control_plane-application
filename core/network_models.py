"""
===============================================================================
Mesh Control Plane V2

File    : network_models.py
Purpose : Common data models used throughout the Mesh Control Plane.

===============================================================================
"""

from dataclasses import dataclass, field
from threading import Lock
from typing import Dict, List, Optional, Tuple
import math
import socket
import struct
import time

HEADER_FORMAT = "!Qd4s"  # 8-byte uint64 seq_num, 8-byte float64 timestamp, 4-byte origin_ip_bytes
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 20 bytes

CHUNK_MAGIC = b"MCPCHK1\x00"
CHUNK_HEADER_FORMAT = "!8sQIIHHB"  # magic(8), msg_id(8), total_wire_len(4), orig_raw_len(4), chunk_idx(2), total_chunks(2), flags(1)
CHUNK_HEADER_SIZE = struct.calcsize(CHUNK_HEADER_FORMAT)  # 29 bytes
MAP_CHUNK_THRESHOLD = 262144          # 256 KB
GENERAL_CHUNK_THRESHOLD = 1200000     # 1.2 MB
DEFAULT_CHUNK_PAYLOAD_SIZE = 200000   # ~200 KB (<= 4 Zenoh 64KB TCP batches)

_MSG_ID_LOCK = Lock()
_MSG_ID_COUNTER = 0


def _next_msg_id() -> int:
    global _MSG_ID_COUNTER
    with _MSG_ID_LOCK:
        _MSG_ID_COUNTER = (_MSG_ID_COUNTER + 1) & 0xFFFFF
        return (int(time.monotonic() * 1000) << 20) | _MSG_ID_COUNTER


# =============================================================================
# Node Information
# =============================================================================

@dataclass
class NodeInfo:
    """
    Represents one AGV or GCS in the mesh.
    """

    node_id: str
    node_type: str

    ip_address: str = ""

    alive: bool = False
    coordinator: bool = False

    status: str = "BOOTING"

    last_seen: float = 0.0

    uptime: float = 0.0


# =============================================================================
# Link Metrics
# =============================================================================

@dataclass
class LinkMetrics:
    """
    Wireless link quality to another node.
    """

    node_id: str

    rssi: float = 0.0
    snr: float = 0.0
    ccq: float = 0.0

    tx_rate: float = 0.0
    rx_rate: float = 0.0

    latency: float = 0.0
    packet_loss: float = 0.0

    available_bandwidth: float = 0.0

    last_updated: float = 0.0


# =============================================================================
# Neighbor Information
# =============================================================================

@dataclass
class NeighborInfo:
    """
    Preferred forwarding neighbors.
    """

    node_id: str

    neighbors: List[str] = field(default_factory=list)


# =============================================================================
# Topic Information
# =============================================================================

@dataclass
class TopicInfo:
    """
    ROS topic information.
    """

    topic_name: str

    publisher: str

    priority: int

    bandwidth: float

    subscribers: List[str] = field(default_factory=list)

    dropped: bool = False


# =============================================================================
# Route Information
# =============================================================================

@dataclass
class RouteInfo:
    """
    End-to-end routing path.
    """

    source: str

    destination: str

    path: List[str] = field(default_factory=list)

    total_cost: float = 0.0


# =============================================================================
# Reservation Information
# =============================================================================

@dataclass
class ReservationInfo:
    """
    Scheduler bandwidth reservation.
    """

    topic_name: str

    reserved_bandwidth: float

    granted: bool = False


# =============================================================================
# Statistics
# =============================================================================

@dataclass
class StatisticsInfo:
    """
    Runtime statistics.
    """

    total_topics: int = 0

    active_nodes: int = 0

    dropped_topics: int = 0

    forwarded_topics: int = 0

    total_bandwidth: float = 0.0


@dataclass
class MeshSample:
    """
    Internal representation of one network message.
    """

    key: str

    payload: bytes

    timestamp: float = field(default_factory=time.time)

    source: str = ""

    priority: int = 5

    bandwidth: float = 0.0

    allowed: bool = True

    sequence_number: int = 0

    origin_ip: str = "127.0.0.1"

    @classmethod
    def pack_payload(cls, seq_num: int = 0, timestamp: float = None, raw_payload: bytes = None, origin_ip: str = "127.0.0.1") -> bytes:
        if timestamp is None:
            timestamp = time.time()
        if raw_payload is None:
            raw_payload = b""
        try:
            ip_bytes = socket.inet_aton(origin_ip)
        except Exception:
            ip_bytes = socket.inet_aton("127.0.0.1")
        header = struct.pack(HEADER_FORMAT, seq_num, timestamp, ip_bytes)
        return header + raw_payload

    @staticmethod
    def unpack_payload(payload: bytes):
        if len(payload) >= HEADER_SIZE:
            try:
                seq_num, timestamp, ip_bytes = struct.unpack(HEADER_FORMAT, payload[:HEADER_SIZE])
                origin_ip = socket.inet_ntoa(ip_bytes)
                return seq_num, timestamp, origin_ip, payload[HEADER_SIZE:]
            except Exception:
                pass
        return 0, 0.0, "127.0.0.1", payload

    @staticmethod
    def encode_transport_frames(
        raw_payload: bytes,
        chunk_threshold: int = MAP_CHUNK_THRESHOLD,
        chunk_size: int = DEFAULT_CHUNK_PAYLOAD_SIZE,
    ) -> List[bytes]:
        """
        Splits large payloads (> chunk_threshold) into 100% lossless raw chunks
        that fit comfortably inside Zenoh's 64 KB batching TX queue without
        compression overhead, fragment drops, or PointCloud2 point decimation.
        Payloads <= chunk_threshold are returned untouched as a single frame.
        """
        if not raw_payload or len(raw_payload) <= chunk_threshold:
            return [raw_payload if raw_payload is not None else b""]

        orig_len = len(raw_payload)
        total_chunks = max(1, math.ceil(orig_len / chunk_size))
        msg_id = _next_msg_id()

        frames: List[bytes] = []
        for idx in range(total_chunks):
            start = idx * chunk_size
            end = min(orig_len, start + chunk_size)
            chunk_hdr = struct.pack(
                CHUNK_HEADER_FORMAT,
                CHUNK_MAGIC,
                msg_id,
                orig_len,
                orig_len,
                idx,
                total_chunks,
                0,
            )
            frames.append(chunk_hdr + raw_payload[start:end])
        return frames


class ChunkReassembler:
    """
    Thread-safe lossless reassembler for MCPCHK1 chunked/compressed MeshSample payloads.
    """

    def __init__(self, ttl_sec: float = 15.0, max_pending_per_stream: int = 4):
        self.ttl_sec = ttl_sec
        self.max_pending_per_stream = max_pending_per_stream
        self._buffers: Dict[Tuple[str, str, int], dict] = {}
        self._lock = Lock()

    def process_frame(self, origin_ip: str, stream_key: str, raw_frame: bytes) -> Tuple[bool, Optional[bytes]]:
        """
        Processes one unpacked MeshSample payload frame.
        Returns (True, full_raw_payload) when complete (or unchunked),
        or (False, None) while awaiting remaining chunks.
        """
        if not raw_frame or len(raw_frame) < CHUNK_HEADER_SIZE or raw_frame[:8] != CHUNK_MAGIC:
            return True, raw_frame

        try:
            _, msg_id, total_wire_len, orig_raw_len, chunk_idx, total_chunks, flags = struct.unpack(
                CHUNK_HEADER_FORMAT, raw_frame[:CHUNK_HEADER_SIZE]
            )
        except Exception:
            return False, None

        if total_chunks == 0 or chunk_idx >= total_chunks:
            return False, None

        chunk_data = raw_frame[CHUNK_HEADER_SIZE:]

        # Fast path for single-chunk compressed frames (no buffering needed)
        if total_chunks == 1:
            return self._finalize(chunk_data, total_wire_len, orig_raw_len, flags)

        buf_key = (origin_ip, stream_key, msg_id)
        now = time.monotonic()

        with self._lock:
            self._evict_stale(now, origin_ip, stream_key)

            entry = self._buffers.get(buf_key)
            if entry is None:
                entry = {
                    "chunks": {},
                    "total_chunks": total_chunks,
                    "total_wire_len": total_wire_len,
                    "orig_raw_len": orig_raw_len,
                    "flags": flags,
                    "created_at": now,
                }
                self._buffers[buf_key] = entry

            entry["chunks"][chunk_idx] = chunk_data
            if len(entry["chunks"]) < total_chunks:
                return False, None

            completed = self._buffers.pop(buf_key)

        wire_bytes = b"".join(completed["chunks"][i] for i in range(total_chunks))
        return self._finalize(wire_bytes, total_wire_len, orig_raw_len, flags)

    def _evict_stale(self, now: float, origin_ip: str, stream_key: str):
        expired = [k for k, v in self._buffers.items() if (now - v["created_at"]) > self.ttl_sec]
        for k in expired:
            self._buffers.pop(k, None)

        same_stream = [k for k in self._buffers.keys() if k[0] == origin_ip and k[1] == stream_key]
        if len(same_stream) >= self.max_pending_per_stream:
            same_stream.sort(key=lambda k: self._buffers[k]["created_at"])
            for old_k in same_stream[: len(same_stream) - self.max_pending_per_stream + 1]:
                self._buffers.pop(old_k, None)

    @staticmethod
    def _finalize(wire_bytes: bytes, total_wire_len: int, orig_raw_len: int, flags: int) -> Tuple[bool, Optional[bytes]]:
        if len(wire_bytes) != total_wire_len or len(wire_bytes) != orig_raw_len:
            return False, None
        return True, wire_bytes
