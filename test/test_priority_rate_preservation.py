#!/usr/bin/env python3
"""
Unit tests verifying Priority-1 heartbeat & control topic isolation, single-key forwarding,
and non-colliding loopback deduplication so origin publish intervals (e.g. 1 Hz) are
preserved 1:1 on GCS.
"""

import os
import sys
import unittest
from threading import Lock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.network_models import MeshSample
from ros.topic_database import TopicRegistry, is_heartbeat_or_health_topic, is_priority_control_topic
from routing.forwarding_engine import ForwardingEngine


class ZeroSubSession:
    def __init__(self):
        self.published = []

    def has_matching_subscribers(self, key):
        return False

    def publish(self, key, payload):
        self.published.append((key, payload))


class TestPriorityRatePreservation(unittest.TestCase):

    def test_topic_classification_for_priority_control_executor(self):
        # Heartbeat & lightweight Priority-1 control/status topics must route to isolated priority executor
        for t in [
            "/heart_beat",
            "/ugv_01/heart_beat",
            "/camera/heartbeat",
            "/motor/heartbeat",
            "/lidar_2d/heartbeat",
            "/lidar_3d/heartbeat",
            "/front_camera/heartbeat",
            "/imu/heartbeat",
            "/sensor_health_status",
            "/ugv_01/rtabmap/info",
            "/ugv_01/rtabmap/global_path",
        ]:
            self.assertTrue(is_priority_control_topic(t), f"Expected priority control topic: {t}")

        # Heavy sensor & compressed media streams must NOT enter the isolated lightweight priority executor
        for heavy in [
            "/lidar_point_cloud",
            "/ugv_01/camera/color/image_raw",
            "/front_cam",
            "/compressed/lidar_point_cloud",
            "/compressed/front_cam",
            "/rtabmap/cloud_obstacles",
        ]:
            self.assertFalse(is_priority_control_topic(heavy), f"Heavy topic must stay off priority executor: {heavy}")

    def test_heartbeat_single_key_no_double_delivery(self):
        session = ZeroSubSession()
        engine = ForwardingEngine(session=session, my_ip="192.168.3.65", device_ns="ugv_01")

        self.assertTrue(engine.has_subscribers("/ugv_01/heart_beat"))
        sample = MeshSample(
            key="/ugv_01/heart_beat",
            payload=b"\x00\x01\x00\x00\x01\x00\x00\x00",
            allowed=True,
            priority=1,
            sequence_number=1,
            origin_ip="192.168.3.65",
        )
        engine.forward(sample)

        # Must forward once strictly on device-namespaced key so GCS does not receive duplicate 2 Hz beats
        self.assertEqual(len(session.published), 1)
        self.assertEqual(session.published[0][0], "filtered/55/ugv_01/heart_beat")

    def test_identical_heartbeat_payload_from_peer_does_not_suppress_local_ugv(self):
        from mesh_node import MeshNode, ROSPublisherBridge

        identical_int32_1 = b"\x00\x01\x00\x00\x01\x00\x00\x00"
        node = object.__new__(MeshNode)
        node.my_dev_ns = "ugv_01"
        node.republished_hashes = {}
        node.republished_lock = Lock()

        # Remote peer heartbeat from ugv_02 arrives on ugv_01
        node._mark_payload_republished(identical_int32_1, ttl_sec=4.0, ros_topic="/ugv_02/heart_beat")

        # Must suppress echo on /ugv_02/heart_beat and unnamespaced /heart_beat
        self.assertTrue(node._is_payload_republished(identical_int32_1, ros_topic="/ugv_02/heart_beat"))
        self.assertTrue(node._is_payload_republished(identical_int32_1, ros_topic="/heart_beat"))
        # Must NEVER suppress ugv_01's own heartbeat!
        self.assertFalse(node._is_payload_republished(identical_int32_1, ros_topic="/ugv_01/heart_beat"))

        bridge = object.__new__(ROSPublisherBridge)
        bridge.device_ns = "ugv_01"
        bridge.last_republished_time = {}
        bridge.republished_lock = Lock()
        import time
        bridge.last_republished_time["/heart_beat"] = time.monotonic()
        bridge.last_republished_time["/ugv_02/heart_beat"] = time.monotonic()
        self.assertTrue(bridge.is_recently_republished("/heart_beat", window_sec=1.0))
        self.assertFalse(bridge.is_recently_republished("/ugv_01/heart_beat", window_sec=1.0))

    def test_priority_topics_loaded(self):
        reg = TopicRegistry()
        topics = reg.all_topics()
        for t in ["/heart_beat", "/camera/heartbeat", "/motor/heartbeat", "/lidar_2d/heartbeat", "/lidar_3d/heartbeat", "/imu/heartbeat", "/sensor_health_status"]:
            self.assertIn(t, topics)
            self.assertEqual(topics[t]["priority"], 1)
            self.assertEqual(topics[t]["status"], "ALLOW")


if __name__ == "__main__":
    unittest.main()
