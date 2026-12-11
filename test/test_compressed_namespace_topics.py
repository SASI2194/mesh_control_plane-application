#!/usr/bin/env python3
"""
Unit tests verifying compressed namespace topic delivery:
1. Classification of streaming compressed topics vs latched compressed map/obstacle topics.
2. Detection of local GCS subscribers running under unpadded namespace aliases (e.g. /gcs_1/swarm_decompressor on gcs_01).
3. Single-key deduplication & chunking compatibility in ForwardingEngine for compressed topics.
4. _deliver_cached_3d_clouds support for cached compressed map/cloud_obstacles.
"""

import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.network_models import MeshSample
from ros.topic_database import (
    is_2d_occupancy_grid_topic,
    is_rtabmap_3d_cloud_topic,
    is_compressed_topic,
    is_compressed_latched_topic,
)
from routing.forwarding_engine import ForwardingEngine


class DummySession:
    def __init__(self, subscribed_keys):
        self.subscribed_keys = set(subscribed_keys)
        self.published = []

    def has_matching_subscribers(self, key):
        return key in self.subscribed_keys

    def publish(self, key, payload):
        self.published.append((key, payload))


class TestCompressedNamespaceTopics(unittest.TestCase):

    def test_compressed_topic_and_latched_classification(self):
        for t in [
            "/ugv_01/compressed/lidar_point_cloud",
            "/ugv_01/compressed/front_cam",
            "/ugv_02/compressed/scan_2d",
            "/compressed/back_cam",
        ]:
            self.assertTrue(is_compressed_topic(t), f"Should detect compressed topic: {t}")
            self.assertFalse(is_compressed_latched_topic(t), f"Streaming compressed topic is not latched: {t}")

        for latched_t in [
            "/ugv_01/compressed/map",
            "/ugv_01/compressed/cloud_obstacles",
            "filtered/55/ugv_02/compressed/map",
            "filtered/55/ugv_02/compressed/cloud_obstacles",
        ]:
            self.assertTrue(is_compressed_topic(latched_t))
            self.assertTrue(is_compressed_latched_topic(latched_t))
            self.assertFalse(is_2d_occupancy_grid_topic(latched_t))
            self.assertFalse(is_rtabmap_3d_cloud_topic(latched_t))

        self.assertFalse(is_compressed_topic("/ugv_01/camera/color/compressedDepth"))
        self.assertFalse(is_compressed_topic("/ugv_01/lidar_point_cloud"))

    def test_gcs_unpadded_namespace_local_subscriber_detection(self):
        """
        Verify swarm_decompressor under /gcs_1 on gcs_01 qualifies as local subscriber,
        while a remote /gcs_02 subscriber not in local_proc_cmds is still rejected.
        """
        from mesh_node import MeshNode

        mn = object.__new__(MeshNode)
        mn.my_dev_ns = "gcs_01"
        local_cmds = {
            "/home/gcs/decompression_ws/install/swarm_decompression_cpp/lib/swarm_decompression_cpp/swarm_decompressor_node --ros-args -r __node:=swarm_decompressor -r __ns:=/gcs_1"
        }

        self.assertTrue(mn._is_local_subscriber("swarm_decompressor", "gcs_1", local_cmds))
        self.assertFalse(mn._is_local_subscriber("remote_viewer", "gcs_02", local_cmds))
        self.assertFalse(mn._is_local_subscriber("compress_ugv_01_main_sensors", "ugv_01", local_cmds))

    def test_compressed_single_key_egress_deduplication(self):
        session = DummySession([
            "filtered/55/ugv_01/compressed/lidar_point_cloud",
            "filtered/55/compressed/lidar_point_cloud",
        ])
        engine = ForwardingEngine(session=session, my_ip="192.168.3.65", device_ns="ugv_01")
        sample = MeshSample(
            key="/ugv_01/compressed/lidar_point_cloud",
            payload=b"comp_lidar_bytes",
            allowed=True,
            priority=1,
            sequence_number=1,
            origin_ip="192.168.3.65",
        )
        engine.forward(sample)

        self.assertEqual([k for k, _ in session.published], ["filtered/55/ugv_01/compressed/lidar_point_cloud"])

    def test_deliver_cached_compressed_latched_topics(self):
        from mesh_node import MeshNode

        class DummyRawSession:
            def __init__(self):
                self.puts = []

            def put(self, key, payload):
                self.puts.append((key, payload))

        class DummyForwardSession:
            def __init__(self):
                self.session = DummyRawSession()

        node = object.__new__(MeshNode)
        node.my_dev_ns = "ugv_01"
        node.my_ip = "192.168.3.65"
        node.forward_session = DummyForwardSession()
        node.latched_payload_cache = {
            "/ugv_01/compressed/map": (b"comp_map_bytes", "192.168.3.65"),
            "/ugv_01/compressed/cloud_obstacles": (b"comp_cloud_bytes", "192.168.3.65"),
        }

        node._deliver_cached_3d_clouds("TEST COMP SYNC")
        out_keys = [k for k, _ in node.forward_session.session.puts]
        self.assertIn("filtered/55/ugv_01/compressed/map", out_keys)
        self.assertIn("filtered/55/ugv_01/compressed/cloud_obstacles", out_keys)

    def test_tf_static_merges_multi_publisher_transforms(self):
        """
        Verify /tf_static merges transforms from multiple publishers (e.g. robot_state_publisher
        sensor frames + descriptor_sharing_node swarm_map -> ugv_01/map) instead of overwriting.
        """
        from rclpy.serialization import deserialize_message, serialize_message
        from geometry_msgs.msg import TransformStamped
        from tf2_msgs.msg import TFMessage
        from mesh_node import MeshNode

        def make_tf_bytes(pairs):
            msg = TFMessage()
            for parent, child in pairs:
                t = TransformStamped()
                t.header.frame_id = parent
                t.child_frame_id = child
                msg.transforms.append(t)
            return serialize_message(msg)

        node = object.__new__(MeshNode)
        node.latched_payload_cache = {}
        node._tf_static_transforms_by_key = {}

        urdf_bytes = make_tf_bytes([
            ("ugv_01/base_footprint", "ugv_01/base_link"),
            ("ugv_01/base_link", "ugv_01/3d_lidar"),
            ("ugv_01/base_link", "ugv_01/2d_lidar_1"),
        ])
        swarm_bytes = make_tf_bytes([("swarm_map", "ugv_01/map")])

        node._cache_latched_payload("/tf_static", urdf_bytes, "192.168.3.65")
        merged_bytes = node._cache_latched_payload("/tf_static", swarm_bytes, "192.168.3.65")

        cached_bytes, cached_origin = node.latched_payload_cache["/tf_static"]
        self.assertEqual(cached_origin, "192.168.3.65")
        self.assertEqual(cached_bytes, merged_bytes)

        merged_msg = deserialize_message(cached_bytes, TFMessage)
        links = {(tr.header.frame_id, tr.child_frame_id) for tr in merged_msg.transforms}
        self.assertEqual(
            links,
            {
                ("ugv_01/base_footprint", "ugv_01/base_link"),
                ("ugv_01/base_link", "ugv_01/3d_lidar"),
                ("ugv_01/base_link", "ugv_01/2d_lidar_1"),
                ("swarm_map", "ugv_01/map"),
            },
        )


if __name__ == "__main__":
    unittest.main()
