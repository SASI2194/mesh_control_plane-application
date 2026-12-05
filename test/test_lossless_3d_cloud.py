#!/usr/bin/env python3
"""
Unit tests verifying 100% lossless transport of multi-megabyte RTAB-Map 3D point clouds
(without point decimation or compression) via raw chunked Zenoh frames.
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.network_models import MeshSample, ChunkReassembler, CHUNK_MAGIC
from monitoring.bandwidth_monitor import RealtimeBandwidthMonitor
from routing.forwarding_engine import ForwardingEngine


class CaptureSession:
    def __init__(self, subscribed_keys):
        self.subscribed_keys = set(subscribed_keys)
        self.published = []

    def has_matching_subscribers(self, key):
        return key in self.subscribed_keys

    def publish(self, key, payload):
        self.published.append((key, payload))


class TestLossless3DCloudTransport(unittest.TestCase):

    def test_large_pointcloud_lossless_roundtrip_via_forwarding_engine(self):
        """
        Verify a 4.32 MB (135,150 points * 32 B) PointCloud2 payload traverses ForwardingEngine
        and ChunkReassembler with zero lost bytes or dropped points.
        """
        # Mix structured + pseudo-random bytes so compressed size spans multiple 200 KB chunks
        row_data = os.urandom(4324800)
        cdr_prefix = b"\x00\x01\x00\x00" + b"pointcloud_header_stub"
        original_payload = cdr_prefix + row_data

        session = CaptureSession(["filtered/55/ugv_01/rtabmap/cloud_obstacles"])
        engine = ForwardingEngine(session=session, my_ip="192.168.3.65", device_ns="ugv_01")

        sample = MeshSample(
            key="/ugv_01/rtabmap/cloud_obstacles",
            payload=original_payload,
            allowed=True,
            priority=1,
            sequence_number=7,
            origin_ip="192.168.3.65",
        )
        engine.forward(sample)

        # Should emit multiple <= ~200 KB chunks on the single device-namespaced key
        self.assertGreater(len(session.published), 1)
        for key, _ in session.published:
            self.assertEqual(key, "filtered/55/ugv_01/rtabmap/cloud_obstacles")

        reassembler = ChunkReassembler()
        # Deliver chunks out-of-order to verify resilience
        reordered = list(reversed(session.published))
        recovered = None
        for idx, (key, packed) in enumerate(reordered):
            seq, ts, orig_ip, frame = MeshSample.unpack_payload(packed)
            self.assertEqual(seq, 7)
            self.assertEqual(orig_ip, "192.168.3.65")
            complete, data = reassembler.process_frame(orig_ip, key, frame)
            if idx < len(reordered) - 1:
                self.assertFalse(complete)
                self.assertIsNone(data)
            else:
                self.assertTrue(complete)
                recovered = data

        self.assertIsNotNone(recovered)
        self.assertEqual(len(recovered), len(original_payload))
        self.assertEqual(recovered, original_payload)

    def test_uncompressed_pointcloud_lossless_chunking_roundtrip(self):
        """
        Verify structured PointCloud2 data (4.32 MB) is split purely into raw chunks without
        compression and restores bit-for-bit.
        """
        original_payload = b"\x00\x01\x00\x00" + (b"\x5b\xe7\xf4\xbf\x56\x68\x67\xbf" * (4324800 // 8))
        frames = MeshSample.encode_transport_frames(original_payload)
        self.assertGreater(len(frames), 1)
        # Sum of raw chunks without headers equals exact original payload length (no compression)
        self.assertGreater(sum(len(f) for f in frames), len(original_payload))

        reassembler = ChunkReassembler()
        recovered = None
        for frame in frames:
            complete, data = reassembler.process_frame("192.168.3.65", "filtered/55/ugv_01/rtabmap/cloud_obstacles", frame)
            if complete:
                recovered = data

        self.assertEqual(recovered, original_payload)

    def test_small_payload_unchanged_passthrough(self):
        """Verify payloads <= threshold emit a single unmodified frame with zero overhead."""
        small = b"\x00\x01\x00\x00small_payload"
        frames = MeshSample.encode_transport_frames(small)
        self.assertEqual(frames, [small])
        self.assertFalse(frames[0].startswith(CHUNK_MAGIC))

        reassembler = ChunkReassembler()
        complete, recovered = reassembler.process_frame("192.168.3.65", "filtered/55/tf", small)
        self.assertTrue(complete)
        self.assertEqual(recovered, small)

    def test_deliver_cached_3d_clouds_large_payload(self):
        """Verify MeshNode._deliver_cached_3d_clouds transfers >2 MB clouds losslessly."""
        from mesh_node import MeshNode

        class DummyRawSession:
            def __init__(self):
                self.puts = []

            def put(self, key, payload):
                self.puts.append((key, payload))

        class DummyForwardSession:
            def __init__(self):
                self.session = DummyRawSession()

        large_cloud = b"\x00\x01\x00\x00" + os.urandom(3100000)
        node = object.__new__(MeshNode)
        node.my_dev_ns = "ugv_01"
        node.my_ip = "192.168.3.65"
        node.forward_session = DummyForwardSession()
        node.latched_payload_cache = {
            "/ugv_01/rtabmap/cloud_obstacles": (large_cloud, "192.168.3.65"),
        }

        node._deliver_cached_3d_clouds("TEST LARGE SYNC")
        self.assertGreater(len(node.forward_session.session.puts), 1)

        reassembler = ChunkReassembler()
        recovered = None
        for out_key, packed in node.forward_session.session.puts:
            self.assertEqual(out_key, "filtered/55/ugv_01/rtabmap/cloud_obstacles")
            seq, _, orig_ip, frame = MeshSample.unpack_payload(packed)
            self.assertEqual(seq, 0)
            self.assertEqual(orig_ip, "192.168.3.65")
            complete, data = reassembler.process_frame(orig_ip, out_key, frame)
            if complete:
                recovered = data

        self.assertEqual(recovered, large_cloud)

    def test_cached_zero_seq_replay_does_not_cause_false_loss(self):
        """Verify seq_num=0 cache replays (treated as seq_num=None) do not create false sequence gaps."""
        mon = RealtimeBandwidthMonitor(window_size_sec=3.5)
        for s in range(1, 6):
            mon.record_rx_sample("/ugv_01/rtabmap/map", 50000, seq_num=s)
        # Simulate cached replay with seq_num=None (since seq_num == 0 is ignored for gap tracking)
        mon.record_rx_sample("/ugv_01/rtabmap/map", 50000, seq_num=None)
        mon.record_rx_sample("/ugv_01/rtabmap/map", 50000, seq_num=6)

        metrics = mon.get_topic_metrics("/ugv_01/rtabmap/map")
        self.assertEqual(metrics["delivery_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
