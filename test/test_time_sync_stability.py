#!/usr/bin/env python3
"""
Regression tests for Time Synchronization & Governance stability:
1. Sensor/data MeshSample arrivals (record_node_activity(origin_ip)) never overwrite clock offsets.
2. Direct HTTP RTT midpoint clock probing computes true clock offset and shields it from lagged
   one-way Zenoh _mesh_heartbeat spikes (e.g. 2s..21s TCP backlog).
3. Fallback minimum-delay envelope rejects transient downward queue spikes on _mesh_heartbeat.
4. apply_time_sync() deduplicates dual-channel HTTP + Zenoh broadcasts via sync_id.
"""

import io
import json
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.network_models import MeshSample
from dashboard.server import TelemetryDataProvider


def _make_provider():
    p = object.__new__(TelemetryDataProvider)
    p.lock = threading.RLock()
    p.node_activity = {}
    p.node_reported_times = {}
    p.node_clock_offsets = {}
    p.node_clock_probe_times = {}
    p._hb_offset_samples = {}
    p._applied_sync_ids = set()
    return p


class TestTimeSyncStability(unittest.TestCase):

    def test_liveness_activity_without_timestamp_preserves_clock_offset(self):
        p = _make_provider()
        p.node_clock_offsets["192.168.3.65"] = 0.025

        p.record_node_activity("192.168.3.65")

        self.assertIn("192.168.3.65", p.node_activity)
        self.assertEqual(p.node_clock_offsets["192.168.3.65"], 0.025)

    def test_http_rtt_probe_shields_offset_from_lagged_zenoh_heartbeat(self):
        p = _make_provider()
        t_vals = iter([1000.000, 1000.020])  # t0, t1 -> midpoint 1000.010, rtt 0.020

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        body = json.dumps({"master_time": 1000.060}).encode("utf-8")

        with patch("dashboard.server.time.time", side_effect=lambda: next(t_vals)):
            with patch("dashboard.server.urllib.request.urlopen", return_value=_FakeResp(body)):
                offset = p.probe_peer_clock_offset("192.168.3.65")

        self.assertAlmostEqual(offset, 0.050, places=3)
        self.assertAlmostEqual(p.node_clock_offsets["192.168.3.65"], 0.050, places=3)

        # Simulate a Zenoh _mesh_heartbeat delayed by 21 seconds behind TCP backlog
        now = time.time()
        p.record_node_activity("192.168.3.65", remote_timestamp=now - 21.0)
        self.assertAlmostEqual(p.node_clock_offsets["192.168.3.65"], 0.050, places=3)

    def test_fallback_minimum_delay_envelope_ignores_downward_spikes(self):
        p = _make_provider()
        base_now = 2000.0

        for step, lag in enumerate([0.02, 2.0, 5.0, 21.0, 8.0, 0.03]):
            with patch("dashboard.server.time.time", return_value=base_now + step * 0.5):
                with patch("dashboard.server.time.monotonic", return_value=100.0 + step * 0.5):
                    p.record_node_activity("192.168.3.66", remote_timestamp=(base_now + step * 0.5) - lag)

        self.assertGreater(p.node_clock_offsets["192.168.3.66"], -0.1)

    def test_apply_time_sync_deduplicates_sync_id(self):
        p = _make_provider()

        class _ProcOk:
            returncode = 0
            stdout = ""
            stderr = ""

        with patch("dashboard.server.subprocess.run", return_value=_ProcOk()) as mock_run:
            first = p.apply_time_sync(1798538600.0, sender_ip="192.168.3.71", sync_id="192.168.3.71:1798538600.000000")
            second = p.apply_time_sync(1798538600.0, sender_ip="192.168.3.71", sync_id="192.168.3.71:1798538600.000000")

        self.assertEqual(first["status"], "SYNCED")
        self.assertEqual(second["status"], "ALREADY_SYNCED")
        # date + hwclock called only on the first sync
        self.assertEqual(mock_run.call_count, 2)

    def test_mesh_node_data_sample_callback_does_not_pass_timestamp_to_offset(self):
        import mesh_node
        from mesh_node import MeshNode

        mn = object.__new__(MeshNode)
        mn.my_ip = "192.168.3.71"
        mn.mapper = type("M", (), {"zenoh_to_ros": lambda self, k: None})()
        mn.forward_session = type("FS", (), {"session": type("S", (), {"put": lambda *a, **kw: None})()})()
        mn.ros_bridge = None
        mn.republished_lock = threading.Lock()
        mn.republished_hashes = {}

        stale_payload = MeshSample.pack_payload(1, time.time() - 19.0, b"payload", origin_ip="192.168.3.65")
        fake_payload = type("ZBytes", (), {"to_bytes": lambda self: stale_payload})()
        fake_sample = type("Sample", (), {"key_expr": "filtered/55/ugv_01/odom", "payload": fake_payload})()

        calls = []

        def fake_record(ip, remote_timestamp=None):
            calls.append((ip, remote_timestamp))

        with patch.object(mesh_node.DATA_PROVIDER, "record_node_activity", side_effect=fake_record):
            mn.callback(fake_sample)

        self.assertEqual(calls, [("192.168.3.65", None)])


if __name__ == "__main__":
    unittest.main()
