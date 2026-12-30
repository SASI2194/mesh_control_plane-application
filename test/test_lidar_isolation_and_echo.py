#!/usr/bin/env python3
"""
Regression tests for:
1. Dedicated raw LiDAR executor & per-subscription callback groups in ROSSubscriberBridge.
2. /tf_static remote-namespace transform stripping & echo replay suppression.
3. Self-namespace exclusion in _demand_monitor_loop (local UGV nodes never self-trigger Zenoh egress).
4. Thread-safe ZenohSession publisher creation & ThreadingHTTPServer dashboard server.
"""

import os
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from dashboard.server import ReusableHTTPServer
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


class TestLidarIsolationAndEcho(unittest.TestCase):

    def test_dashboard_http_server_is_multithreaded(self):
        self.assertTrue(issubclass(ReusableHTTPServer, ThreadingHTTPServer))
        self.assertTrue(ReusableHTTPServer.daemon_threads)
        self.assertGreaterEqual(ReusableHTTPServer.request_queue_size, 32)

    def test_zenoh_session_get_publisher_thread_safe(self):
        sess = ZenohSession("config/zenoh/zenoh_peer_tcp.json5")
        mock_z = MagicMock()
        mock_z.declare_publisher.side_effect = lambda k: f"pub:{k}"
        sess.session = mock_z

        results = []

        def worker():
            results.append(sess.get_publisher("filtered/55/ugv_01/lidar_point_cloud"))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(mock_z.declare_publisher.call_count, 1)
        self.assertEqual(results, ["pub:filtered/55/ugv_01/lidar_point_cloud"] * 8)

    @unittest.skipUnless(HAS_RCLPY, "requires rclpy and tf2_msgs")
    def test_tf_static_strips_remote_transforms_and_deduplicates_echo(self):
        from mesh_node import MeshNode, ROSPublisherBridge

        class _StubRegistry:
            def exists(self, topic):
                return topic in ("/tf_static", "/lidar_point_cloud")

            def all_topics(self):
                return {"/tf_static": {"priority": 1}, "/lidar_point_cloud": {"priority": 1}}

            def get(self, topic):
                return {"priority": 1}

            def is_system_topic(self, topic):
                return topic == "/tf_static"

        class _StubBw:
            def __init__(self):
                self.seq = 0

            def record_tx_sample(self, topic, size):
                self.seq += 1
                return self.seq

        class _StubScheduler:
            allowed_topics = {"/tf_static", "/lidar_point_cloud"}

        class _StubForwarding:
            def __init__(self):
                self.samples = []

            def forward(self, sample):
                self.samples.append(sample)

        class _StubBridge:
            def is_recently_republished(self, topic, window_sec=1.0):
                return topic == "/tf_static"

        mn = object.__new__(MeshNode)
        mn.my_dev_ns = "ugv_01"
        mn.my_ip = "192.168.3.65"
        mn.ros_bridge = _StubBridge()
        mn.registry = _StubRegistry()
        mn.bw_monitor = _StubBw()
        mn.scheduler = _StubScheduler()
        mn.forwarding = _StubForwarding()
        mn._is_payload_republished = lambda payload, ros_topic=None: False

        # First /tf_static with mixed local + remote transforms: remote must be stripped
        mixed = _make_tf_bytes([
            ("ugv_01/base_link", "ugv_01/lidar", 0, 0),
            ("ugv_02/base_link", "ugv_02/lidar", 0, 0),
        ])
        mn.on_local_ros_message("/tf_static", mixed)
        self.assertEqual(len(mn.forwarding.samples), 1)
        out_msg = deserialize_message(mn.forwarding.samples[0].payload, TFMessage)
        self.assertEqual(
            [(t.header.frame_id, t.child_frame_id) for t in out_msg.transforms],
            [("ugv_01/base_link", "ugv_01/lidar")],
        )

        # Identical /tf_static re-emitted while recently republished must be suppressed
        mn.on_local_ros_message("/tf_static", mixed)
        self.assertEqual(len(mn.forwarding.samples), 1)

        # Topics explicitly prefixed for another fleet robot must never be forwarded
        mn.on_local_ros_message("/ugv_02/lidar_point_cloud", b"remote_cloud")
        self.assertEqual(len(mn.forwarding.samples), 1)

        # ROSPublisherBridge must also drop echoed local transforms on /tf_static
        class _DummyPub:
            def __init__(self):
                self.msgs = []

            def publish(self, m):
                self.msgs.append(m)

        class _DummyNode:
            def __init__(self):
                self.pubs = {}

            def create_publisher(self, cls, topic, qos):
                p = _DummyPub()
                self.pubs[topic] = p
                return p

        d_node = _DummyNode()
        pub_bridge = object.__new__(ROSPublisherBridge)
        pub_bridge.node = d_node
        pub_bridge.device_ns = "ugv_01"
        pub_bridge.registry = None
        pub_bridge.topic_types = {"/tf_static": TFMessage}
        pub_bridge.publishers = {}
        pub_bridge.republished_lock = threading.Lock()
        pub_bridge.last_republished_time = {}

        pub_bridge.publish_message("/tf_static", mixed, origin_ip="192.168.3.66")
        self.assertEqual(len(d_node.pubs["/tf_static"].msgs), 1)
        self.assertEqual(
            [(t.header.frame_id, t.child_frame_id) for t in d_node.pubs["/tf_static"].msgs[0].transforms],
            [("ugv_02/base_link", "ugv_02/lidar")],
        )

    def test_demand_monitor_ignores_own_device_namespace_and_compress_nodes(self):
        import mesh_node

        class _DummySubInfo:
            def __init__(self, node_name, node_namespace):
                self.node_name = node_name
                self.node_namespace = node_namespace

        class _DummyRosNode:
            def get_topic_names_and_types(self):
                return [
                    ("/ugv_01/camera/color/image_raw", ["sensor_msgs/msg/Image"]),
                    ("/ugv_02/lidar_point_cloud", ["sensor_msgs/msg/PointCloud2"]),
                ]

            def get_subscriptions_info_by_topic(self, topic):
                if topic == "/ugv_01/camera/color/image_raw":
                    return [_DummySubInfo("compress_ugv_01_main_sensors", "/ugv_01")]
                if topic == "/ugv_02/lidar_point_cloud":
                    return [_DummySubInfo("rviz", "/")]
                return []

        class _StubPeer:
            def __init__(self):
                self.subscribed = []

            def subscribe(self, key, cb):
                self.subscribed.append(key)
                return MagicMock()

        mn = object.__new__(mesh_node.MeshNode)
        mn.running = True
        mn.my_dev_ns = "ugv_01"
        mn.peer = _StubPeer()
        mn.forward_session = MagicMock()
        mn.callback = lambda s: None
        mn.active_demand_subs = {}
        mn.latched_payload_cache = {}
        mn.ros_bridge = MagicMock()
        mn.ros_bridge.node = _DummyRosNode()
        mn.forwarding = MagicMock()
        mn.forwarding.has_subscribers.return_value = False
        mn.registry = MagicMock()
        mn.registry.is_system_topic.return_value = False
        mn.registry.all_topics.return_value = {
            "/camera/color/image_raw": {"name": "/camera/color/image_raw"},
            "/lidar_point_cloud": {"name": "/lidar_point_cloud"},
        }
        mn._get_local_process_cmdlines = lambda: {"rviz2"}

        def stop_after_one_pass(_sec):
            mn.running = False

        with patch("mesh_node.time.sleep", side_effect=stop_after_one_pass):
            mn._demand_monitor_loop()

        self.assertNotIn("filtered/55/ugv_01/camera/color/image_raw", mn.peer.subscribed)
        self.assertIn("filtered/55/ugv_02/lidar_point_cloud", mn.peer.subscribed)


if __name__ == "__main__":
    unittest.main()
