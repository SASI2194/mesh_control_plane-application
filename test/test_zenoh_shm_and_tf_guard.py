#!/usr/bin/env python3
"""
Regression tests for:
1. Disabling Zenoh Shared Memory (SHM) in config/zenoh/zenoh_peer_tcp.json5,
   mesh_transport.zenoh_session.ZenohSession.connect(), and mesh_node.py ZENOH_CONFIG_OVERRIDE.
2. Dynamic /tf echo prevention and monotonic timestamp guarding in
   ROSPublisherBridge.publish_message() and MeshNode.on_local_ros_message().
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import zenoh
from mesh_transport.zenoh_session import ZenohSession

try:
    from rclpy.serialization import deserialize_message, serialize_message
    from geometry_msgs.msg import TransformStamped
    from tf2_msgs.msg import TFMessage
    HAS_RCLPY = True
except ImportError:
    HAS_RCLPY = False


def _make_tf_bytes(entries):
    msg = TFMessage()
    for frame_id, child_frame_id, sec, nanosec in entries:
        t = TransformStamped()
        t.header.frame_id = frame_id
        t.header.stamp.sec = sec
        t.header.stamp.nanosec = nanosec
        t.child_frame_id = child_frame_id
        t.transform.rotation.w = 1.0
        msg.transforms.append(t)
    return serialize_message(msg)


class _DummyPublisher:
    def __init__(self, topic):
        self.topic = topic
        self.messages = []

    def publish(self, msg):
        self.messages.append(msg)


class _DummyNode:
    def __init__(self):
        self.created_publishers = {}

    def create_publisher(self, msg_class, topic, qos):
        pub = _DummyPublisher(topic)
        self.created_publishers[topic] = pub
        return pub


class TestZenohShmAndTfGuard(unittest.TestCase):

    def test_zenoh_peer_tcp_config_disables_shm(self):
        cfg_path = os.path.join(PROJECT_ROOT, "config", "zenoh", "zenoh_peer_tcp.json5")
        cfg = zenoh.Config.from_file(cfg_path)
        self.assertIs(json.loads(cfg.get_json("transport/shared_memory/enabled")), False)

    def test_zenoh_session_connect_overrides_shm_enabled_true(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json5", delete=False) as tf:
            tf.write('{ mode: "peer", transport: { shared_memory: { enabled: true } } }\n')
            tmp_cfg_path = tf.name

        captured = {}

        def fake_zenoh_open(config):
            captured["config"] = config
            return object()

        try:
            with patch("mesh_transport.zenoh_session.zenoh.open", side_effect=fake_zenoh_open):
                sess = ZenohSession(config_file=tmp_cfg_path)
                sess.connect()
            self.assertIn("config", captured)
            self.assertIs(
                json.loads(captured["config"].get_json("transport/shared_memory/enabled")),
                False,
            )
        finally:
            if os.path.exists(tmp_cfg_path):
                os.unlink(tmp_cfg_path)

    def test_mesh_node_sets_zenoh_config_override_disabling_shm(self):
        import mesh_node  # noqa: F401
        override = os.environ.get("ZENOH_CONFIG_OVERRIDE", "")
        self.assertIn("transport/shared_memory/enabled=false", override)

    @unittest.skipUnless(HAS_RCLPY, "requires rclpy and tf2_msgs")
    def test_ros_publisher_bridge_drops_local_tf_echo_and_stale_stamps(self):
        from mesh_node import ROSPublisherBridge

        node = _DummyNode()
        bridge = object.__new__(ROSPublisherBridge)
        bridge.node = node
        bridge.device_ns = "ugv_01"
        bridge.registry = None
        bridge.topic_types = {"/tf": TFMessage}
        bridge.publishers = {}
        bridge.republished_lock = threading.Lock()
        bridge.last_republished_time = {}

        payload = _make_tf_bytes([
            ("ugv_01/odom", "ugv_01/base_link", 100, 500),
            ("ugv_02/odom", "ugv_02/base_link", 100, 500),
        ])
        bridge.publish_message("/tf", payload, origin_ip="192.168.3.66")

        self.assertIn("/tf", node.created_publishers)
        self.assertIn("/ugv_02/tf", node.created_publishers)
        self.assertEqual(len(node.created_publishers["/tf"].messages), 1)
        published = node.created_publishers["/tf"].messages[0]
        self.assertEqual(
            [(t.header.frame_id, t.child_frame_id) for t in published.transforms],
            [("ugv_02/odom", "ugv_02/base_link")],
        )

        # Same or older timestamp for ugv_02/odom -> ugv_02/base_link must be dropped
        stale_payload = _make_tf_bytes([
            ("ugv_02/odom", "ugv_02/base_link", 100, 500),
        ])
        bridge.publish_message("/tf", stale_payload, origin_ip="192.168.3.66")
        self.assertEqual(len(node.created_publishers["/tf"].messages), 1)

    @unittest.skipUnless(HAS_RCLPY, "requires rclpy and tf2_msgs")
    def test_on_local_ros_message_strips_remote_robot_transforms_on_global_tf(self):
        from mesh_node import MeshNode

        class _StubRegistry:
            def exists(self, topic):
                return topic == "/tf"

            def all_topics(self):
                return {"/tf": {"priority": 1}}

            def get(self, topic):
                return {"priority": 1}

            def is_system_topic(self, topic):
                return topic == "/tf"

        class _StubBw:
            def __init__(self):
                self.seq = 0

            def record_tx_sample(self, topic, size):
                self.seq += 1
                return self.seq

        class _StubScheduler:
            allowed_topics = {"/tf"}

        class _StubForwarding:
            def __init__(self):
                self.samples = []

            def forward(self, sample):
                self.samples.append(sample)

        mn = object.__new__(MeshNode)
        mn.my_dev_ns = "ugv_01"
        mn.my_ip = "192.168.3.65"
        mn.ros_bridge = None
        mn.registry = _StubRegistry()
        mn.bw_monitor = _StubBw()
        mn.scheduler = _StubScheduler()
        mn.forwarding = _StubForwarding()
        mn._is_payload_republished = lambda payload, ros_topic=None: False

        mixed_tf = _make_tf_bytes([
            ("ugv_01/odom", "ugv_01/base_link", 200, 1),
            ("ugv_02/odom", "ugv_02/base_link", 200, 1),
        ])
        mn.on_local_ros_message("/tf", mixed_tf)

        self.assertEqual(len(mn.forwarding.samples), 1)
        forwarded_msg = deserialize_message(mn.forwarding.samples[0].payload, TFMessage)
        self.assertEqual(
            [(t.header.frame_id, t.child_frame_id) for t in forwarded_msg.transforms],
            [("ugv_01/odom", "ugv_01/base_link")],
        )

        only_remote_tf = _make_tf_bytes([
            ("ugv_02/odom", "ugv_02/base_link", 201, 1),
        ])
        mn.on_local_ros_message("/tf", only_remote_tf)
        self.assertEqual(len(mn.forwarding.samples), 1)


if __name__ == "__main__":
    unittest.main()
