#!/usr/bin/env python3

"""
===============================================================================

Mesh Control Plane

Test Suite: NetMetal Port Traffic Filtering, 20 kB/s Threshold & Option 2 Probe

Verifies that:
1. _get_netmetal_interfaces() resolves only the interface connected to the
   configured NetMetal AX radio IP (ignoring unrelated NICs such as wlp2s0).
2. _get_physical_interface_traffic_rate() counts /proc/net/dev bytes strictly
   for NetMetal-connected interfaces and ignores sub-0.5s micro-burst dt.
3. is_actively_connected_to_network() enforces the 20.0 kB/s threshold so local
   RouterOS polling noise (< 20 kB/s) does not block failover.
4. _handle_disconnected_30s_probe() enforces the 15s disconnection guard,
   starts disconnected nodes in STATION_BRIDGE first (Option 2), then toggles
   to AP after switching_interval_seconds.

===============================================================================
"""

import io
import os
import sys
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from dashboard.server import TelemetryDataProvider


def _make_provider():
    p = TelemetryDataProvider.__new__(TelemetryDataProvider)
    p.lock = threading.RLock()
    p.local_ip = "192.168.3.71"
    p.node_activity = {}
    p.local_hw_peers = []
    return p


class TestFailoverLinkProtection(unittest.TestCase):

    def test_netmetal_interface_resolution_uses_radio_ip_route(self):
        p = _make_provider()

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["ip", "route", "get"] and cmd[3] == "192.168.3.8":
                return types.SimpleNamespace(
                    returncode=0,
                    stdout="192.168.3.8 dev enp3s0 src 192.168.3.71 uid 1000\n",
                )
            if cmd[:4] == ["ip", "-o", "-4", "addr"]:
                return types.SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "1: lo    inet 127.0.0.1/8 scope host lo\n"
                        "2: enp3s0 inet 192.168.3.71/24 brd 192.168.3.255 scope global enp3s0\n"
                        "3: wlp2s0 inet 192.168.15.23/24 brd 192.168.15.255 scope global wlp2s0\n"
                    ),
                )
            return types.SimpleNamespace(returncode=1, stdout="")

        with patch("dashboard.server.subprocess.run", side_effect=fake_run):
            ifaces = p._get_netmetal_interfaces("192.168.3.71")

        self.assertEqual(ifaces, {"enp3s0"})

    def test_traffic_rate_ignores_non_netmetal_interfaces_and_uses_20kbps_threshold(self):
        p = _make_provider()
        p._get_netmetal_interfaces = MagicMock(return_value={"enp3s0"})
        p._get_local_ips = MagicMock(return_value={"127.0.0.1", "192.168.3.71", "192.168.15.23"})

        proc_t0 = (
            "Inter-|   Receive | Transmit\n"
            " face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n"
            "    lo: 100000 100 0 0 0 0 0 0 100000 100 0 0 0 0 0 0\n"
            "enp3s0: 10000 10 0 0 0 0 0 0 2000 10 0 0 0 0 0 0\n"
            "wlp2s0: 10000 10 0 0 0 0 0 0 2000 10 0 0 0 0 0 0\n"
        )
        # +1s: enp3s0 increases by 15 kB (15360 B < 20 kB/s), while wlp2s0 spikes by 500 kB
        proc_t1 = (
            "Inter-|   Receive | Transmit\n"
            " face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n"
            "    lo: 200000 200 0 0 0 0 0 0 200000 200 0 0 0 0 0 0\n"
            "enp3s0: 22000 20 0 0 0 0 0 0 5360 20 0 0 0 0 0 0\n"
            "wlp2s0: 512000 200 0 0 0 0 0 0 12000 50 0 0 0 0 0 0\n"
        )
        # +2s: enp3s0 increases by 25 kB (25600 B >= 20 kB/s)
        proc_t2 = (
            "Inter-|   Receive | Transmit\n"
            " face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n"
            "    lo: 200000 200 0 0 0 0 0 0 200000 200 0 0 0 0 0 0\n"
            "enp3s0: 42000 40 0 0 0 0 0 0 10960 40 0 0 0 0 0 0\n"
            "wlp2s0: 512000 200 0 0 0 0 0 0 12000 50 0 0 0 0 0 0\n"
        )

        with patch("dashboard.server.time.time", return_value=1000.0), patch(
            "builtins.open", return_value=io.StringIO(proc_t0)
        ):
            connected, _ = p.is_actively_connected_to_network("192.168.3.71")
            self.assertFalse(connected)

        with patch("dashboard.server.time.time", return_value=1001.0), patch(
            "builtins.open", return_value=io.StringIO(proc_t1)
        ):
            connected, _ = p.is_actively_connected_to_network("192.168.3.71")
            self.assertFalse(connected)
            self.assertAlmostEqual(p._last_traffic_rate_kBps, 15.0, places=2)

        with patch("dashboard.server.time.time", return_value=1002.0), patch(
            "builtins.open", return_value=io.StringIO(proc_t2)
        ):
            connected, reason = p.is_actively_connected_to_network("192.168.3.71")
            self.assertTrue(connected)
            self.assertIn("25.0 kB/s", reason)

    def test_traffic_rate_returns_zero_when_no_netmetal_interface(self):
        p = _make_provider()
        p._get_netmetal_interfaces = MagicMock(return_value=set())
        with patch("dashboard.server.time.time", return_value=1000.0):
            rate = p._get_physical_interface_traffic_rate("192.168.3.71")
        self.assertEqual(rate, 0.0)

    def test_disconnected_probe_starts_in_station_bridge_first_option_2(self):
        p = _make_provider()
        p.is_actively_connected_to_network = MagicMock(return_value=(False, "disconnected"))
        p._promote_local_radio_hardware = MagicMock()
        p._demote_local_radio_hardware = MagicMock()

        # t=1000: Disconnection timer begins (Condition C 15s guard)
        with patch("dashboard.server.time.time", return_value=1000.0):
            p._handle_disconnected_30s_probe("192.168.3.71", switching_interval=60.0)
        p._promote_local_radio_hardware.assert_not_called()
        p._demote_local_radio_hardware.assert_not_called()

        # t=1010: Still under 15s guard
        with patch("dashboard.server.time.time", return_value=1010.0):
            p._handle_disconnected_30s_probe("192.168.3.71", switching_interval=60.0)
        p._promote_local_radio_hardware.assert_not_called()
        p._demote_local_radio_hardware.assert_not_called()

        # t=1016: Past 15s guard -> Option 2 starts in STATION_BRIDGE
        with patch("dashboard.server.time.time", return_value=1016.0):
            p._handle_disconnected_30s_probe("192.168.3.71", switching_interval=60.0)
        self.assertEqual(p._probe_state, "STATION_BRIDGE")
        p._demote_local_radio_hardware.assert_called_once()
        p._promote_local_radio_hardware.assert_not_called()

        # t=1050 (34s < 60s): Holds STATION_BRIDGE
        with patch("dashboard.server.time.time", return_value=1050.0):
            p._handle_disconnected_30s_probe("192.168.3.71", switching_interval=60.0)
        self.assertEqual(p._probe_state, "STATION_BRIDGE")
        p._promote_local_radio_hardware.assert_not_called()

        # t=1077 (61s >= 60s): Toggles STATION_BRIDGE -> AP
        with patch("dashboard.server.time.time", return_value=1077.0):
            p._handle_disconnected_30s_probe("192.168.3.71", switching_interval=60.0)
        self.assertEqual(p._probe_state, "AP")
        p._promote_local_radio_hardware.assert_called_once_with(force=True)

        # t=1138 (61s >= 60s): Toggles AP -> STATION_BRIDGE
        p._demote_local_radio_hardware.reset_mock()
        with patch("dashboard.server.time.time", return_value=1138.0):
            p._handle_disconnected_30s_probe("192.168.3.71", switching_interval=60.0)
        self.assertEqual(p._probe_state, "STATION_BRIDGE")
        p._demote_local_radio_hardware.assert_called_once_with(force=True)

        # Link returns -> resets probe timers
        p.is_actively_connected_to_network = MagicMock(return_value=(True, "Active peer"))
        with patch("dashboard.server.time.time", return_value=1140.0):
            p._handle_disconnected_30s_probe("192.168.3.71", switching_interval=60.0)
        self.assertEqual(p._probe_state_start, 0.0)
        self.assertEqual(p._last_disconnected_time, 0.0)

    def test_wifi2_vap_does_not_block_ugv_demotion_when_wifi2_is_ap(self):
        """
        Regression test: on UGV radios that have wifi2_vap in opposite mode
        (station-bridge while wifi2 is ap), current_hardware_mode must reflect
        wifi2 (AP) so demotion runs when GCS heartbeat arrives.
        """
        p = _make_provider()
        live_details = {
            "total_interfaces": 3,
            "active_interfaces": 2,
            "interfaces": [
                {"name": "wifi1", "mode": "AP"},
                {"name": "wifi2", "mode": "AP"},
                {"name": "wifi2_vap", "mode": "STATION-BRIDGE"},
            ],
        }
        p._update_current_hardware_mode(live_details)

        self.assertEqual(p.current_hardware_mode, "AP")

        with patch("hardware.routeros_client.RouterOSClient") as mock_cls:
            mock_client = mock_cls.return_value
            mock_client.demote_to_station_bridge.return_value = True
            p._demote_local_radio_hardware()
            mock_client.demote_to_station_bridge.assert_called_once()
            self.assertEqual(p.current_hardware_mode, "STATION_BRIDGE")

    def test_wired_ether1_neighbor_does_not_trigger_active_wifi_registration(self):
        p = _make_provider()
        p._get_physical_interface_traffic_rate = MagicMock(return_value=0.0)
        p._get_local_ips = MagicMock(return_value={"127.0.0.1", "192.168.3.65"})

        # Wired neighbor on ether1 with 0 Wi-Fi registrations -> must stay disconnected
        p.local_hw_peers = [{"ip": "192.168.3.250", "interface": "ether1"}]
        p.local_wifi_reg_count = 0
        connected, _ = p.is_actively_connected_to_network("192.168.3.65")
        self.assertFalse(connected)

        # Active Wi-Fi registration -> connected
        p.local_wifi_reg_count = 1
        connected, reason = p.is_actively_connected_to_network("192.168.3.65")
        self.assertTrue(connected)
        self.assertIn("Wi-Fi registration", reason)


if __name__ == "__main__":
    unittest.main()
