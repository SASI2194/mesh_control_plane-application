#!/usr/bin/env python3
"""
Regression tests for:
1. RouterOS Master AP / Station-Bridge virtual interface loop prevention (wifi2_vsb / wifi2_vap).
2. Dynamic Option-A access-list chain steering and automatic failover / stranded-client cleanup.
3. /lidar_point_cloud 256 KB chunking & single-key egress deduplication in ForwardingEngine.
4. Per-origin sequence-gap tracking and sliding-window decay in RealtimeBandwidthMonitor.
"""

import os
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.network_models import ChunkReassembler, MeshSample
from dashboard.server import TelemetryDataProvider
from hardware.routeros_client import RouterOSClient
from monitoring.bandwidth_monitor import RealtimeBandwidthMonitor
from routing.forwarding_engine import ForwardingEngine


class _DummySession:
    def __init__(self, subscribed_keys):
        self.subscribed_keys = set(subscribed_keys)
        self.published = []

    def has_matching_subscribers(self, key):
        return key in self.subscribed_keys

    def publish(self, key, payload):
        self.published.append((key, payload))


def _make_provider():
    p = TelemetryDataProvider.__new__(TelemetryDataProvider)
    p.lock = threading.RLock()
    p.local_ip = "192.168.3.71"
    p.mesh_node_running = True
    p.current_hardware_mode = "AP"
    p.node_activity = {}
    p.local_hw_peers = []
    p._chain_steered_macs = {}
    p._chain_steer_cooldowns = {}
    p._last_chain_steer_action = 0.0
    p._known_radio_mac_map = {}
    p.nodes = [
        {"id": "GCS-01", "ip": "192.168.3.71", "type": "GCS", "status": "ONLINE"},
        {
            "id": "UGV-01",
            "ip": "192.168.3.65",
            "type": "UGV",
            "status": "ONLINE",
            "wifi_details": {
                "interfaces": [
                    {"name": "wifi2", "mode": "STATION-BRIDGE", "disabled": False},
                    {"name": "wifi2_vap", "mode": "AP", "disabled": False},
                ]
            },
        },
        {
            "id": "UGV-02",
            "ip": "192.168.3.66",
            "type": "UGV",
            "status": "ONLINE",
            "wifi_details": {
                "interfaces": [
                    {"name": "wifi2", "mode": "STATION-BRIDGE", "disabled": False},
                    {"name": "wifi2_vap", "mode": "AP", "disabled": False},
                ]
            },
        },
    ]
    return p


class TestChainSteeringAndLidarLoss(unittest.TestCase):

    def test_routeros_promote_disables_virtual_slaves_and_demote_handles_gcs_vs_ugv(self):
        client = RouterOSClient(host="192.168.3.8")
        client._rest_set_wifi_interface = MagicMock(return_value=True)
        client.remove_wifi_access_rules = MagicMock(return_value=0)

        client.promote_to_master_ap()
        client._rest_set_wifi_interface.assert_any_call("wifi2_vap", mode="station-bridge", disabled=True)
        client._rest_set_wifi_interface.assert_any_call("wifi2_vsb", mode="station-bridge", disabled=True)
        client._rest_set_wifi_interface.assert_any_call("wifi2", mode="ap", disabled=False)

        client._rest_set_wifi_interface.reset_mock()
        client.demote_to_station_bridge(is_gcs=True)
        client._rest_set_wifi_interface.assert_any_call("wifi2", mode="station-bridge", disabled=False)
        client._rest_set_wifi_interface.assert_any_call("wifi2_vsb", mode="station-bridge", disabled=True)

        client._rest_set_wifi_interface.reset_mock()
        client.demote_to_station_bridge(is_gcs=False)
        client._rest_set_wifi_interface.assert_any_call("wifi2", mode="station-bridge", disabled=False)
        client._rest_set_wifi_interface.assert_any_call("wifi2_vap", mode="ap", disabled=False)
        client._rest_set_wifi_interface.assert_any_call("wifi2_vsb", mode="station-bridge", disabled=True)

    def test_dynamic_chain_steering_steers_overflow_and_cleans_up_on_keeper_loss(self):
        p = _make_provider()
        p._get_radio_ip_map = MagicMock(
            return_value={
                "192.168.3.71": "192.168.3.8",
                "192.168.3.65": "192.168.3.2",
                "192.168.3.66": "192.168.3.3",
            }
        )
        now = time.time()
        p.node_activity = {"192.168.3.65": now, "192.168.3.66": now}

        hw_peers = [
            {"mac": "04:F4:1C:D3:A5:76", "ip": "192.168.3.2"},
            {"mac": "F4:1E:57:04:B2:E7", "ip": "192.168.3.3"},
        ]
        wifi_regs = [
            {"interface": "wifi2", "mac-address": "04:F4:1C:D3:A5:76", "signal": "-60"},
            {"interface": "wifi2", "mac-address": "F4:1E:57:04:B2:E7", "signal": "-63"},
        ]

        mock_client = MagicMock()
        mock_client.get_wifi_access_list.return_value = []
        mock_client.add_wifi_access_rule.return_value = True

        p._reconcile_chain_steering(
            my_ip="192.168.3.71",
            local_radio_ip="192.168.3.8",
            local_node_id="GCS-01",
            wifi_regs=wifi_regs,
            hw_peers=hw_peers,
            priority_order=["GCS-01", "UGV-01", "UGV-02"],
            client=mock_client,
        )

        # UGV-01 kept as higher-priority relay; UGV-02 steered via mcp_chain_steer:UGV-01
        mock_client.add_wifi_access_rule.assert_called_once_with(
            interface="wifi2",
            mac_address="F4:1E:57:04:B2:E7",
            action="reject",
            comment="mcp_chain_steer:UGV-01",
        )

        # Now simulate UGV-01 going offline (heartbeat expired > 15s) -> rule must be removed
        p.node_activity["192.168.3.65"] = now - 20.0
        mock_client.get_wifi_access_list.return_value = [
            {
                ".id": "*10",
                "interface": "wifi2",
                "mac-address": "F4:1E:57:04:B2:E7",
                "action": "reject",
                "comment": "mcp_chain_steer:UGV-01",
            }
        ]
        p._reconcile_chain_steering(
            my_ip="192.168.3.71",
            local_radio_ip="192.168.3.8",
            local_node_id="GCS-01",
            wifi_regs=[{"interface": "wifi2", "mac-address": "04:F4:1C:D3:A5:76", "signal": "-60"}],
            hw_peers=hw_peers,
            priority_order=["GCS-01", "UGV-01", "UGV-02"],
            client=mock_client,
        )
        mock_client.remove_wifi_access_rules.assert_called_once_with(
            comment_prefix="mcp_chain_steer",
            mac_address="F4:1E:57:04:B2:E7",
            interface="wifi2",
        )

    def test_lidar_point_cloud_chunks_at_256kb_and_deduplicates_single_key(self):
        payload_950kb = b"\x00\x01\x00\x00" + os.urandom(950000)
        session = _DummySession([
            "filtered/55/ugv_02/lidar_point_cloud",
            "filtered/55/lidar_point_cloud",
        ])
        engine = ForwardingEngine(session=session, my_ip="192.168.3.66", device_ns="ugv_02")

        sample = MeshSample(
            key="/ugv_02/lidar_point_cloud",
            payload=payload_950kb,
            allowed=True,
            priority=1,
            sequence_number=42,
            origin_ip="192.168.3.66",
        )
        engine.forward(sample)

        # Must split 950 KB into ~5 lossless chunks (< 256 KB each) and publish ONLY to device-namespaced key
        self.assertGreaterEqual(len(session.published), 5)
        self.assertTrue(all(k == "filtered/55/ugv_02/lidar_point_cloud" for k, _ in session.published))

        reassembler = ChunkReassembler()
        recovered = None
        for key, packed in session.published:
            seq, _, orig_ip, frame = MeshSample.unpack_payload(packed)
            self.assertEqual(seq, 42)
            complete, data = reassembler.process_frame(orig_ip, key, frame)
            if complete:
                recovered = data
        self.assertEqual(recovered, payload_950kb)

    def test_bandwidth_monitor_separates_sequences_by_origin_and_decays_window(self):
        mon = RealtimeBandwidthMonitor(window_size_sec=3.5)

        # Interleave two different origins sharing /tf with independent sequence spaces
        for i in range(1, 6):
            mon.record_rx_sample("/tf", 120, seq_num=100 + i, origin_id="192.168.3.65")
            mon.record_rx_sample("/tf", 120, seq_num=5000 + i, origin_id="192.168.3.66")

        m_tf = mon.get_topic_metrics("/tf")
        self.assertEqual(m_tf["delivery_pct"], 100.0)

        # Verify single-origin gap decays after loss_window_sec
        t_base = [1000.0]
        with patch("monitoring.bandwidth_monitor.time.monotonic", side_effect=lambda: t_base[0]):
            mon2 = RealtimeBandwidthMonitor(window_size_sec=3.5)
            mon2.record_rx_sample("/ugv_02/lidar_point_cloud", 900000, seq_num=1, origin_id="192.168.3.66")
            mon2.record_rx_sample("/ugv_02/lidar_point_cloud", 900000, seq_num=3, origin_id="192.168.3.66")  # 1 gap
            self.assertLess(mon2.get_topic_metrics("/ugv_02/lidar_point_cloud")["delivery_pct"], 100.0)

            t_base[0] = 1015.0  # past 10s loss window
            mon2.record_rx_sample("/ugv_02/lidar_point_cloud", 900000, seq_num=4, origin_id="192.168.3.66")
            mon2.record_rx_sample("/ugv_02/lidar_point_cloud", 900000, seq_num=5, origin_id="192.168.3.66")
            self.assertEqual(mon2.get_topic_metrics("/ugv_02/lidar_point_cloud")["delivery_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
