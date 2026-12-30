#!/usr/bin/env python3

"""
==============================================================================

Mesh Control Plane

Main Application with Real-Time Dynamic Topic Bandwidth Measurement, Dual Tx/Rx Role Tracking,
Application Heartbeat Protocol, Sequence Tracking, Congestion Control, Telemetry Server, and Loggers.

==============================================================================
"""

import hashlib
import os
import socket
import time
from threading import Thread, Lock

# Enforce RULE 1: Inter-Device Zenoh Transport Policy with Zenoh RMW & Device-Based Node Sharing
os.environ["ROS_LOCALHOST_ONLY"] = "0"
os.environ["RMW_IMPLEMENTATION"] = "rmw_zenoh_cpp"
if "ROS_DOMAIN_ID" not in os.environ:
    os.environ["ROS_DOMAIN_ID"] = "55"
_zenoh_override = os.environ.get("ZENOH_CONFIG_OVERRIDE", "").strip()
if "transport/shared_memory/enabled" not in _zenoh_override:
    os.environ["ZENOH_CONFIG_OVERRIDE"] = (
        f"{_zenoh_override};transport/shared_memory/enabled=false"
        if _zenoh_override
        else "transport/shared_memory/enabled=false"
    )

from mesh_transport.zenoh_session import ZenohSession
from mesh_transport.topic_receiver import TopicReceiver
from mesh_transport.key_mapper import KeyMapper

from routing.forwarding_engine import ForwardingEngine

from scheduler.bandwidth_scheduler import BandwidthScheduler
from scheduler.admission_controller import AdmissionController
from scheduler.congestion_controller import CongestionController

from ros.topic_database import (
    TopicRegistry,
    is_2d_occupancy_grid_topic,
    is_rtabmap_3d_cloud_topic,
    is_raw_lidar_pointcloud_topic,
    is_heartbeat_or_health_topic,
    is_priority_control_topic,
    is_compressed_topic,
    is_compressed_latched_topic,
)
from utils.config_manager import ConfigManager
from utils.scheduler_logger import SchedulerLogger
from monitoring.bandwidth_monitor import RealtimeBandwidthMonitor
from dashboard.server import start_dashboard_background, DATA_PROVIDER

from core.network_models import MeshSample, ChunkReassembler, MAP_CHUNK_THRESHOLD
from mesh_transport.zenoh_session import resolve_zenoh_config_path


PEER_CONFIG = resolve_zenoh_config_path("/home/nvidia/ws_rmw_zenoh/src/rmw_zenoh-humble/rmw_zenoh_cpp/config/tcp/zenoh_peer_tcp.json5")


def get_message_class(type_str: str):
    """
    Dynamically imports ROS 2 message class from type string.
    Examples:
        'std_msgs/msg/String' -> std_msgs.msg.String
        'sensor_msgs/msg/Image' -> sensor_msgs.msg.Image
        'sensor_msgs/msg/CameraInfo' -> sensor_msgs.msg.CameraInfo
    """
    try:
        import importlib
        parts = type_str.replace('/', '.').split('.')
        if len(parts) >= 3:
            pkg = parts[0]
            sub = parts[1]
            cls_name = parts[2]
            mod = importlib.import_module(f"{pkg}.{sub}")
            return getattr(mod, cls_name)
    except Exception:
        pass
    from std_msgs.msg import String
    return String


IP_TO_NAMESPACE = {
    "192.168.3.65": "ugv_01",
    "192.168.3.66": "ugv_02",
    "192.168.3.67": "ugv_03",
    "192.168.3.68": "ugv_04",
    "192.168.3.69": "ugv_05",
    "192.168.3.70": "ugv_06",
    "192.168.3.71": "gcs_01",
    "192.168.3.72": "gcs_02",
    "192.168.3.73": "gcs_03",
}

def get_device_namespace(ip_str):
    if not ip_str:
        return None
    return IP_TO_NAMESPACE.get(ip_str.strip())


class ROSPublisherBridge:
    """
    Native ROS 2 Publisher Bridge.
    Subscribes to Zenoh mesh transport topics and re-publishes incoming payloads onto local ROS 2 DDS graph.
    """

    def __init__(self, registry, device_ns=None):
        self.publishers = {}
        self.topic_types = {}
        self.node = None
        self.registry = registry
        self.device_ns = device_ns
        self.last_republished_time = {}
        self.republished_lock = Lock()
        try:
            import rclpy
            from std_msgs.msg import String, Int32
            from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy, DurabilityPolicy
            if not rclpy.ok():
                rclpy.init()
            node_name = f"mesh_control_plane_receiver_{device_ns}" if device_ns else "mesh_control_plane_receiver"
            self.node = rclpy.create_node(node_name)
            default_sensor_qos = QoSProfile(
                depth=10,
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.VOLATILE,
                history=HistoryPolicy.KEEP_LAST
            )
            # Register native ROS 2 topic /mesh_wifi_telemetry for inter-device radio status broadcast
            self.telemetry_pub = self.node.create_publisher(String, "/mesh_wifi_telemetry", 10)
            self.publishers["/mesh_wifi_telemetry"] = self.telemetry_pub
            self.topic_types["/mesh_wifi_telemetry"] = String

            # Register device-namespaced status topics (Int32: 1 or 0) for active network and AP role
            if device_ns:
                self._status_topics = {
                    "active_network": [f"/{device_ns}/mesh_active_network"],
                    "ap_status": [f"/{device_ns}/mesh_ap_status"],
                }
            else:
                self._status_topics = {
                    "active_network": ["/mesh_active_network"],
                    "ap_status": ["/mesh_ap_status"],
                }
            for status_topic_list in self._status_topics.values():
                for st_topic in status_topic_list:
                    self.publishers[st_topic] = self.node.create_publisher(Int32, st_topic, 10)
                    self.topic_types[st_topic] = Int32

            # Pre-register ALLOWED topics from config/topics.yaml and system_topics.yaml
            for topic_name, topic_info in registry.all_topics().items():
                type_str = topic_info.get("type", "std_msgs/msg/String")
                msg_class = get_message_class(type_str)
                self.topic_types[topic_name] = msg_class
                if not topic_name.startswith("/"):
                    self.topic_types["/" + topic_name] = msg_class
                base_t = topic_name if topic_name.startswith("/") else "/" + topic_name
                for fleet_ns in IP_TO_NAMESPACE.values():
                    self.topic_types[f"/{fleet_ns}{base_t}"] = msg_class

                is_sys = registry.is_system_topic(topic_name)
                is_latched = any(k in topic_name for k in ["robot_description", "tf_static", "map_metadata"]) or is_2d_occupancy_grid_topic(topic_name) or is_rtabmap_3d_cloud_topic(topic_name) or is_compressed_latched_topic(topic_name)
                is_hb = is_heartbeat_or_health_topic(topic_name)
                
                topics_to_prereg = []
                base_t = topic_name if topic_name.startswith("/") else "/" + topic_name
                if is_sys:
                    # System infrastructure topics (/tf, /tf_static, /clock, /rosout) MUST be global un-namespaced ONLY
                    topics_to_prereg.append(base_t)
                else:
                    # Application sensor topics:
                    # Only pre-register publishers for REMOTE fleet entities (f_ns != device_ns).
                    # A robot must NEVER create duplicate publishers for its own local sensor/SLAM topics.
                    if not device_ns:
                        topics_to_prereg.append(base_t)

                    # For latched state topics and heartbeat/health aliveness topics,
                    # pre-register publishers across REMOTE fleet entities so subscribers (e.g. ros2 topic echo on GCS)
                    # discover and receive them immediately at origin interval rate without startup delay.
                    if is_latched or is_hb:
                        if not device_ns and base_t not in topics_to_prereg:
                            topics_to_prereg.append(base_t)
                        for f_ns in IP_TO_NAMESPACE.values():
                            if f_ns == device_ns:
                                continue  # NEVER pre-register publishers for the local node's own namespace!
                            f_top = f"/{f_ns}{base_t}"
                            if f_top not in topics_to_prereg:
                                topics_to_prereg.append(f_top)
                        if is_2d_occupancy_grid_topic(base_t):
                            for m_base in ["/map", "/rtabmap/map"]:
                                if not device_ns and m_base not in topics_to_prereg:
                                    topics_to_prereg.append(m_base)
                                for f_ns in IP_TO_NAMESPACE.values():
                                    if f_ns == device_ns:
                                        continue
                                    f_m = f"/{f_ns}{m_base}"
                                    if f_m not in topics_to_prereg:
                                        topics_to_prereg.append(f_m)
                        if is_rtabmap_3d_cloud_topic(base_t):
                            for c_base in ["/rtabmap/cloud_obstacles", "/rtabmap/cloud_map", "/rtabmap/cloud_ground", "/rtabmap/octomap_grid"]:
                                if not device_ns and c_base not in topics_to_prereg:
                                    topics_to_prereg.append(c_base)
                                for f_ns in IP_TO_NAMESPACE.values():
                                    if f_ns == device_ns:
                                        continue
                                    f_c = f"/{f_ns}{c_base}"
                                    if f_c not in topics_to_prereg:
                                        topics_to_prereg.append(f_c)

                for sys_topic in topics_to_prereg:
                    if sys_topic not in self.publishers:
                        pub_durability = DurabilityPolicy.TRANSIENT_LOCAL if is_latched else DurabilityPolicy.VOLATILE
                        if is_2d_occupancy_grid_topic(sys_topic) or is_rtabmap_3d_cloud_topic(sys_topic) or is_compressed_latched_topic(sys_topic):
                            pub_depth = 1
                        elif is_latched or "tf" in sys_topic:
                            pub_depth = 100
                        else:
                            pub_depth = 10
                        pub_reliability = ReliabilityPolicy.BEST_EFFORT if (is_compressed_topic(sys_topic) and not is_compressed_latched_topic(sys_topic)) else ReliabilityPolicy.RELIABLE
                        pub_qos = QoSProfile(
                            depth=pub_depth,
                            reliability=pub_reliability,
                            durability=pub_durability,
                            history=HistoryPolicy.KEEP_LAST
                        )
                        target_msg_class = msg_class
                        if is_rtabmap_3d_cloud_topic(sys_topic):
                            if "octomap" in sys_topic:
                                target_msg_class = get_message_class("nav_msgs/msg/OccupancyGrid")
                            else:
                                target_msg_class = get_message_class("sensor_msgs/msg/PointCloud2")
                        elif is_2d_occupancy_grid_topic(sys_topic):
                            target_msg_class = get_message_class("nav_msgs/msg/OccupancyGrid")
                        pub = self.node.create_publisher(target_msg_class, sys_topic, pub_qos)
                        self.publishers[sys_topic] = pub
                        self.topic_types[sys_topic] = target_msg_class

            from rclpy.executors import MultiThreadedExecutor
            self.executor = MultiThreadedExecutor(num_threads=4)
            self.executor.add_node(self.node)
            self.thread = Thread(target=self._spin_loop, daemon=True)
            self.thread.start()
            print(f"[INFO] ROS 2 Native Publisher Bridge active (Local namespace: {device_ns})")
        except Exception as e:
            print(f"[WARNING] ROS 2 Native Publisher Bridge initialization warning: {e}")

    def _spin_loop(self):
        try:
            if hasattr(self, 'executor') and self.executor:
                self.executor.spin()
            elif self.node:
                import rclpy
                rclpy.spin(self.node)
        except Exception:
            pass

    def publish_telemetry(self, json_str):
        if not self.node or "/mesh_wifi_telemetry" not in self.publishers:
            return
        try:
            from std_msgs.msg import String
            msg = String()
            msg.data = json_str
            self.publishers["/mesh_wifi_telemetry"].publish(msg)
        except Exception:
            pass

    def publish_device_status(self, active_network, ap_status):
        """Publishes device-namespaced status (1 or 0) to /<device_ns>/mesh_active_network and /<device_ns>/mesh_ap_status."""
        if not self.node:
            return
        try:
            from std_msgs.msg import Int32
            ns_prefix = f"/{self.device_ns}" if getattr(self, "device_ns", None) else ""
            status_map = getattr(self, "_status_topics", None) or {
                "active_network": [f"{ns_prefix}/mesh_active_network"],
                "ap_status": [f"{ns_prefix}/mesh_ap_status"],
            }
            net_msg = Int32()
            net_msg.data = 1 if active_network else 0
            for t in status_map.get("active_network", []):
                pub = self.publishers.get(t)
                if pub:
                    pub.publish(net_msg)

            ap_msg = Int32()
            ap_msg.data = 1 if ap_status else 0
            for t in status_map.get("ap_status", []):
                pub = self.publishers.get(t)
                if pub:
                    pub.publish(ap_msg)
        except Exception:
            pass

    def publish_message(self, ros_topic, raw_payload, origin_ip=None):
        if not self.node:
            return
        try:
            from std_msgs.msg import String
            from rclpy.serialization import deserialize_message
            msg_class = self.topic_types.get(ros_topic)
            if not msg_class and hasattr(self, 'registry') and self.registry:
                for t_name in sorted(self.registry.all_topics().keys(), key=len, reverse=True):
                    t_clean = t_name if t_name.startswith("/") else "/" + t_name
                    if ros_topic == t_clean or ros_topic.endswith(t_clean):
                        msg_class = get_message_class(self.registry.get(t_name).get("type", "std_msgs/msg/String"))
                        break
            if not msg_class:
                if is_2d_occupancy_grid_topic(ros_topic):
                    msg_class = get_message_class("nav_msgs/msg/OccupancyGrid")
                elif is_rtabmap_3d_cloud_topic(ros_topic):
                    if "octomap" in ros_topic:
                        msg_class = get_message_class("nav_msgs/msg/OccupancyGrid")
                    else:
                        msg_class = get_message_class("sensor_msgs/msg/PointCloud2")
                elif "tf" in ros_topic:
                    msg_class = get_message_class("tf2_msgs/msg/TFMessage")
                else:
                    msg_class = String

            msg = deserialize_message(raw_payload, msg_class)

            # Dynamically publish on Device Namespaced topic if origin_ip is provided,
            # while mirroring transform topics (/tf, /tf_static) to both global and device-namespaced topics.
            is_transform = ros_topic == "/tf" or ros_topic == "/tf_static" or ros_topic.endswith("/tf") or ros_topic.endswith("/tf_static")

            # Strict Monotonic Timestamp & Echo Guard for /tf and /tf_static:
            # Drop echoed local-robot transforms on both /tf and /tf_static, and drop
            # stale/duplicate dynamic /tf timestamps to prevent TF_OLD_DATA and /tf loops.
            if is_transform and hasattr(msg, 'transforms'):
                is_static_tf = "static" in ros_topic
                if not hasattr(self, '_last_tf_stamps'):
                    self._last_tf_stamps = {}
                local_ns_prefixes = (f"{self.device_ns}/", f"/{self.device_ns}/") if (origin_ip and getattr(self, 'device_ns', None)) else ()
                filtered_tf = []
                for t in msg.transforms:
                    f_id = getattr(t.header, 'frame_id', '') or ''
                    c_id = getattr(t, 'child_frame_id', '') or ''
                    if local_ns_prefixes and (f_id.startswith(local_ns_prefixes) or c_id.startswith(local_ns_prefixes)):
                        continue
                    if not is_static_tf:
                        pair_key = (f_id, c_id)
                        cur_stamp = (t.header.stamp.sec, t.header.stamp.nanosec)
                        last_stamp = self._last_tf_stamps.get(pair_key)
                        if last_stamp and cur_stamp <= last_stamp:
                            continue
                        self._last_tf_stamps[pair_key] = cur_stamp
                    filtered_tf.append(t)
                if not filtered_tf:
                    return
                msg.transforms = filtered_tf

            is_sys = hasattr(self, 'registry') and self.registry and self.registry.is_system_topic(ros_topic)
            if not is_sys and not is_transform:
                SYSTEM_NAMES = {"/tf", "/tf_static", "/clock", "/rosout", "/parameter_events"}
                if ros_topic in SYSTEM_NAMES or any(ros_topic.endswith(st) for st in SYSTEM_NAMES):
                    is_sys = True

            is_latched_topic = any(k in ros_topic for k in ["robot_description", "tf_static", "map_metadata"]) or is_2d_occupancy_grid_topic(ros_topic) or is_rtabmap_3d_cloud_topic(ros_topic) or is_compressed_latched_topic(ros_topic)
            from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy, HistoryPolicy

            targets_to_publish = []
            if is_transform:
                gtf = "/tf_static" if "static" in ros_topic else "/tf"
                targets_to_publish.append(gtf)
                if origin_ip:
                    ns = get_device_namespace(origin_ip)
                    if ns:
                        nstf = f"/{ns}/tf_static" if "static" in ros_topic else f"/{ns}/tf"
                        if nstf not in targets_to_publish:
                            targets_to_publish.append(nstf)
            elif is_sys:
                clean_sys = "/" + ros_topic.split("/")[-1] if "/" in ros_topic else ros_topic
                if clean_sys not in ["/clock", "/rosout", "/parameter_events"]:
                    clean_sys = ros_topic if ros_topic.startswith("/") else "/" + ros_topic
                targets_to_publish.append(clean_sys)
            elif origin_ip:
                ns = get_device_namespace(origin_ip)
                if ns:
                    if ros_topic.startswith(f"/{ns}") or ros_topic.startswith("/ugv_") or ros_topic.startswith("/gcs_"):
                        ns_topic = ros_topic
                        # Also resolve the base (unnamespaced) variant so unnamespaced consumers receive it
                        for dev_prefix in ["ugv_", "gcs_"]:
                            if ros_topic.lstrip("/").startswith(dev_prefix):
                                base_variant = "/" + "/".join(ros_topic.lstrip("/").split("/")[1:])
                                if base_variant not in targets_to_publish and base_variant != "/":
                                    targets_to_publish.append(base_variant)
                                break
                    else:
                        ns_topic = f"/{ns}{ros_topic}" if ros_topic.startswith("/") else f"/{ns}/{ros_topic}"
                        # Publish to base topic as well so unnamespaced consumers (ros2 topic echo) receive data
                        base_variant = ros_topic if ros_topic.startswith("/") else "/" + ros_topic
                        if base_variant not in targets_to_publish:
                            targets_to_publish.append(base_variant)
                else:
                    ns_topic = ros_topic if ros_topic.startswith("/") else "/" + ros_topic
                targets_to_publish.append(ns_topic)

                # For 2D occupancy grid maps and RTAB-Map 3D cloud maps:
                # Only set header.stamp to local clock time if it was uninitialized (sec == 0)
                # to preserve exact timestamp synchronization with the robot's TF transforms.
                if is_2d_occupancy_grid_topic(ros_topic) or is_rtabmap_3d_cloud_topic(ros_topic):
                    if hasattr(msg, 'header') and hasattr(self, 'node') and self.node:
                        if getattr(msg.header.stamp, 'sec', 0) == 0:
                            msg.header.stamp = self.node.get_clock().now().to_msg()
                if is_2d_occupancy_grid_topic(ros_topic):
                    for m_cand in ["/map", "/rtabmap/map"]:
                        if m_cand not in targets_to_publish:
                            targets_to_publish.append(m_cand)
                        if ns:
                            ns_m = f"/{ns}{m_cand}"
                            if ns_m not in targets_to_publish:
                                targets_to_publish.append(ns_m)
            else:
                ns_topic = ros_topic if ros_topic.startswith("/") else "/" + ros_topic
                targets_to_publish.append(ns_topic)
                if is_2d_occupancy_grid_topic(ros_topic) or is_rtabmap_3d_cloud_topic(ros_topic):
                    if hasattr(msg, 'header') and hasattr(self, 'node') and self.node:
                        if getattr(msg.header.stamp, 'sec', 0) == 0:
                            msg.header.stamp = self.node.get_clock().now().to_msg()
                if is_2d_occupancy_grid_topic(ros_topic):
                    for m_cand in ["/map", "/rtabmap/map"]:
                        if m_cand not in targets_to_publish:
                            targets_to_publish.append(m_cand)

            for target_t in targets_to_publish:
                t_durability = DurabilityPolicy.TRANSIENT_LOCAL if ("static" in target_t or is_latched_topic or is_compressed_latched_topic(target_t)) else DurabilityPolicy.VOLATILE
                if target_t not in self.publishers:
                    if is_2d_occupancy_grid_topic(target_t) or is_rtabmap_3d_cloud_topic(target_t) or is_compressed_latched_topic(target_t):
                        pub_depth = 1
                    elif is_transform or "static" in target_t or is_latched_topic:
                        pub_depth = 100
                    else:
                        pub_depth = 10
                    pub_reliability = ReliabilityPolicy.BEST_EFFORT if (is_compressed_topic(target_t) and not is_compressed_latched_topic(target_t)) else ReliabilityPolicy.RELIABLE
                    pub_qos = QoSProfile(
                        depth=pub_depth,
                        reliability=pub_reliability,
                        durability=t_durability,
                        history=HistoryPolicy.KEEP_LAST
                    )
                    pub = self.node.create_publisher(msg_class, target_t, pub_qos)
                    self.publishers[target_t] = pub
                    self.topic_types[target_t] = msg_class
                    print(f"[INFO] Created dynamic ROS 2 publisher: {target_t} (Durability: {t_durability.name})")

                self.publishers[target_t].publish(msg)
                with self.republished_lock:
                    self.last_republished_time[target_t] = time.monotonic()
        except Exception as ex:
            print(f"[ROS PUB ERROR] Failed to publish message on {ros_topic}: {ex}", flush=True)

    def is_recently_republished(self, ros_topic, window_sec=1.0):
        with self.republished_lock:
            now = time.monotonic()
            last_t = self.last_republished_time.get(ros_topic, 0.0)
            if (now - last_t) < window_sec:
                return True
            # Never match our own local device-namespaced topics against remote unnamespaced mirrors
            if self.device_ns and ros_topic.startswith(f"/{self.device_ns}/"):
                return False
            clean = ros_topic.lstrip("/")
            for t, val in self.last_republished_time.items():
                clean_t = t.lstrip("/")
                if clean_t == clean or clean_t.endswith("/" + clean) or clean.endswith("/" + clean_t):
                    if (now - val) < window_sec:
                        return True
            return False


class ROSSubscriberBridge:
    """
    Native ROS 2 Subscriber Bridge.
    Subscribes to native ROS 2 topics published by external ROS 2 nodes (e.g. RealSense camera),
    serializes their payloads, and passes them to mesh_node's on_local_ros_message handler for Zenoh mesh transmission.
    """

    def __init__(self, registry, on_ros_msg_cb, node=None, device_ns=None):
        self.subscribers = {}
        self.registry = registry
        self.device_ns = device_ns
        self.on_ros_msg_cb = on_ros_msg_cb
        self.node = node
        try:
            import rclpy
            from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy, DurabilityPolicy
            from rclpy.serialization import serialize_message
            self.serialize_message = serialize_message

            if not self.node:
                if not rclpy.ok():
                    rclpy.init()
                node_name = f"mesh_control_plane_transmitter_{device_ns}" if device_ns else "mesh_control_plane_transmitter"
                self.node = rclpy.create_node(node_name)
                from rclpy.executors import MultiThreadedExecutor
                self.executor = MultiThreadedExecutor(num_threads=6)
                self.executor.add_node(self.node)

            # Dedicated high-priority node and executor strictly for system transforms (/tf, /tf_static)
            # to prevent queue buildup and GIL contention behind heavy sensor topics (PointCloud2, Image).
            if not rclpy.ok():
                rclpy.init()
            from rclpy.executors import SingleThreadedExecutor
            tf_node_name = f"mesh_control_plane_tf_transmitter_{device_ns}" if device_ns else "mesh_control_plane_tf_transmitter"
            self.tf_node = rclpy.create_node(tf_node_name)
            self.tf_executor = SingleThreadedExecutor()
            self.tf_executor.add_node(self.tf_node)

            # Dedicated isolated node and executor strictly for raw 3D LiDAR PointCloud2 streams
            # so 20 Hz PointCloud2 delivery is never starved behind heavy camera callbacks.
            lidar_node_name = f"mesh_control_plane_lidar_transmitter_{device_ns}" if device_ns else "mesh_control_plane_lidar_transmitter"
            self.lidar_node = rclpy.create_node(lidar_node_name)
            self.lidar_executor = SingleThreadedExecutor()
            self.lidar_executor.add_node(self.lidar_node)

            # Dedicated isolated node and executor strictly for RTAB-Map 2D/3D maps, obstacle clouds, and latched state topics
            # so low-frequency TRANSIENT_LOCAL SLAM updates are never starved behind 300+ Mbps camera/LiDAR callbacks.
            map_node_name = f"mesh_control_plane_map_transmitter_{device_ns}" if device_ns else "mesh_control_plane_map_transmitter"
            self.map_node = rclpy.create_node(map_node_name)
            self.map_executor = SingleThreadedExecutor()
            self.map_executor.add_node(self.map_node)

            # Dedicated isolated node and executor strictly for Priority-1 lightweight control/heartbeat/status topics
            # (/heart_beat, */heartbeat, /sensor_health_status, /rtabmap/info, /rtabmap/global_path, etc.)
            # so 1 Hz aliveness and priority topics always transmit at exact origin interval without 700+ Mbps sensor starvation.
            prio_node_name = f"mesh_control_plane_priority_transmitter_{device_ns}" if device_ns else "mesh_control_plane_priority_transmitter"
            self.priority_node = rclpy.create_node(prio_node_name)
            self.priority_executor = SingleThreadedExecutor()
            self.priority_executor.add_node(self.priority_node)

            # Dedicated isolated node and executor strictly for compressed namespace topics (/compressed/*)
            # so compressed streams transmit at exact origin rate without waiting behind 700+ Mbps raw sensors.
            comp_node_name = f"mesh_control_plane_compressed_transmitter_{device_ns}" if device_ns else "mesh_control_plane_compressed_transmitter"
            self.compressed_node = rclpy.create_node(comp_node_name)
            self.compressed_executor = SingleThreadedExecutor()
            self.compressed_executor.add_node(self.compressed_node)

            sensor_sub_qos = QoSProfile(
                depth=30,
                reliability=ReliabilityPolicy.BEST_EFFORT,
                history=HistoryPolicy.KEEP_LAST
            )
            for topic_name, topic_info in registry.all_topics().items():
                status = str(topic_info.get("status", "ALLOW")).upper()
                if status == "DENY" or "compressedDepth" in topic_name or "theora" in topic_name:
                    continue

                type_str = topic_info.get("type", "std_msgs/msg/String")
                msg_class = get_message_class(type_str)

                def make_cb(t_name):
                    return lambda msg: self._handle_ros_message(t_name, msg)

                is_transform = topic_name == "/tf" or topic_name == "/tf_static" or topic_name.endswith("/tf") or topic_name.endswith("/tf_static")
                is_sys = registry.is_system_topic(topic_name)

                targets_to_sub = []
                if is_transform:
                    gtf = topic_name if topic_name.startswith("/") else "/" + topic_name
                    targets_to_sub.append(gtf)
                    if device_ns:
                        nstf = f"/{device_ns}{gtf}"
                        if nstf not in targets_to_sub:
                            targets_to_sub.append(nstf)
                elif is_sys:
                    targets_to_sub.append(topic_name if topic_name.startswith("/") else "/" + topic_name)
                else:
                    # Subscribe to BOTH the base (unnamespaced) topic and the device-namespaced topic.
                    # Standard ROS 2 drivers (LiDAR, RealSense, RTAB-Map) publish on /lidar_point_cloud etc.
                    # RViz and other consumers subscribe on /ugv_01/lidar_point_cloud.
                    # Subscribing to both ensures we capture sensor data regardless of driver convention.
                    base_t = topic_name if topic_name.startswith("/") else "/" + topic_name
                    targets_to_sub.append(base_t)
                    if device_ns:
                        ns_t = f"/{device_ns}{base_t}"
                        if ns_t not in targets_to_sub:
                            targets_to_sub.append(ns_t)
                    # For 2D map topics, subscribe to both /map and /rtabmap/map (and device-namespaced variants)
                    if is_2d_occupancy_grid_topic(base_t):
                        for m_alt in ["/map", "/rtabmap/map"]:
                            if m_alt not in targets_to_sub:
                                targets_to_sub.append(m_alt)
                            if device_ns:
                                ns_m_alt = f"/{device_ns}{m_alt}"
                                if ns_m_alt not in targets_to_sub:
                                    targets_to_sub.append(ns_m_alt)

                    # For RTAB-Map 3D cloud topics, subscribe to base and device-namespaced variants
                    if is_rtabmap_3d_cloud_topic(base_t):
                        for c_alt in ["/rtabmap/cloud_obstacles", "/rtabmap/cloud_map", "/rtabmap/cloud_ground", "/rtabmap/octomap_grid"]:
                            if c_alt not in targets_to_sub:
                                targets_to_sub.append(c_alt)
                            if device_ns:
                                ns_c_alt = f"/{device_ns}{c_alt}"
                                if ns_c_alt not in targets_to_sub:
                                    targets_to_sub.append(ns_c_alt)

                for target_topic in targets_to_sub:
                    if target_topic not in self.subscribers:
                        is_transform_sub = target_topic == "/tf" or target_topic == "/tf_static" or target_topic.endswith("/tf") or target_topic.endswith("/tf_static")
                        is_comp_sub = is_compressed_topic(target_topic)
                        is_comp_latched = is_compressed_latched_topic(target_topic)
                        is_latched_sub = any(k in target_topic for k in ["robot_description", "tf_static", "map_metadata"]) or is_2d_occupancy_grid_topic(target_topic) or is_rtabmap_3d_cloud_topic(target_topic) or is_comp_latched
                        is_prio_ctrl = is_priority_control_topic(target_topic)
                        sub_durability = DurabilityPolicy.TRANSIENT_LOCAL if is_latched_sub else DurabilityPolicy.VOLATILE
                        sub_reliability = ReliabilityPolicy.RELIABLE if (is_transform_sub or is_latched_sub or is_prio_ctrl) else ReliabilityPolicy.BEST_EFFORT
                        # For dynamic transform (/tf), keep queue depth lean (depth=10) on the dedicated TF node
                        # so transforms are dispatched in real-time (< 1ms) and can never suffer queue buffer lag.
                        # For high-volume 3D clouds and occupancy grid maps, keep depth lean (depth=5) to eliminate RAM exhaustion.
                        if is_comp_latched:
                            sub_depth = 1
                        elif is_2d_occupancy_grid_topic(target_topic) or is_rtabmap_3d_cloud_topic(target_topic):
                            sub_depth = 5
                        elif is_latched_sub:
                            sub_depth = 100
                        elif is_transform_sub:
                            sub_depth = 10
                        else:
                            sub_depth = 30
                        sub_qos = QoSProfile(
                            depth=sub_depth,
                            reliability=sub_reliability,
                            durability=sub_durability,
                            history=HistoryPolicy.KEEP_LAST
                        )
                        is_raw_lidar_sub = is_raw_lidar_pointcloud_topic(target_topic)
                        if is_transform_sub and hasattr(self, 'tf_node') and self.tf_node:
                            sub_node = self.tf_node
                        elif is_raw_lidar_sub and hasattr(self, 'lidar_node') and self.lidar_node:
                            sub_node = self.lidar_node
                        elif is_comp_sub and hasattr(self, 'compressed_node') and self.compressed_node:
                            sub_node = self.compressed_node
                        elif is_latched_sub and hasattr(self, 'map_node') and self.map_node:
                            sub_node = self.map_node
                        elif is_prio_ctrl and hasattr(self, 'priority_node') and self.priority_node:
                            sub_node = self.priority_node
                        else:
                            sub_node = self.node

                        # Resolve exact message class for each alt target (e.g. octomap_grid is OccupancyGrid, clouds are PointCloud2)
                        target_msg_class = msg_class
                        if is_rtabmap_3d_cloud_topic(target_topic):
                            if "octomap" in target_topic:
                                target_msg_class = get_message_class("nav_msgs/msg/OccupancyGrid")
                            else:
                                target_msg_class = get_message_class("sensor_msgs/msg/PointCloud2")
                        elif is_2d_occupancy_grid_topic(target_topic):
                            target_msg_class = get_message_class("nav_msgs/msg/OccupancyGrid")

                        cb_kwargs = {}
                        if sub_node is self.node:
                            try:
                                from rclpy.callback_groups import MutuallyExclusiveCallbackGroup
                                cb_kwargs["callback_group"] = MutuallyExclusiveCallbackGroup()
                            except Exception:
                                pass

                        try:
                            sub = sub_node.create_subscription(
                                target_msg_class,
                                target_topic,
                                make_cb(target_topic),
                                sub_qos,
                                raw=True,
                                **cb_kwargs
                            )
                        except TypeError:
                            sub = sub_node.create_subscription(
                                target_msg_class,
                                target_topic,
                                make_cb(target_topic),
                                sub_qos,
                                **cb_kwargs
                            )
                        self.subscribers[target_topic] = sub

            # Start all executor spin threads AFTER all subscriptions are registered to avoid rclpy waitset race conditions
            if hasattr(self, 'executor') and self.executor:
                self.thread = Thread(target=self._spin_loop, daemon=True)
                self.thread.start()
            if hasattr(self, 'tf_executor') and self.tf_executor:
                self.tf_thread = Thread(target=self._tf_spin_loop, daemon=True)
                self.tf_thread.start()
            if hasattr(self, 'lidar_executor') and self.lidar_executor:
                self.lidar_thread = Thread(target=self._lidar_spin_loop, daemon=True)
                self.lidar_thread.start()
            if hasattr(self, 'map_executor') and self.map_executor:
                self.map_thread = Thread(target=self._map_spin_loop, daemon=True)
                self.map_thread.start()
            if hasattr(self, 'priority_executor') and self.priority_executor:
                self.priority_thread = Thread(target=self._priority_spin_loop, daemon=True)
                self.priority_thread.start()
            if hasattr(self, 'compressed_executor') and self.compressed_executor:
                self.compressed_thread = Thread(target=self._compressed_spin_loop, daemon=True)
                self.compressed_thread.start()

            print(f"[INFO] ROS 2 Native Subscriber Bridge active (Dedicated TF, Raw LiDAR, Map/3D-Cloud, Priority-1 & Compressed nodes, zero-copy raw capture for base + /{device_ns}/...)")
        except Exception as e:
            print(f"[WARNING] ROS 2 Native Subscriber Bridge initialization warning: {e}")

    def _spin_loop(self):
        try:
            if hasattr(self, 'executor') and self.executor:
                self.executor.spin()
            elif self.node:
                import rclpy
                rclpy.spin(self.node)
        except Exception:
            pass

    def _tf_spin_loop(self):
        try:
            if hasattr(self, 'tf_executor') and self.tf_executor:
                self.tf_executor.spin()
            elif hasattr(self, 'tf_node') and self.tf_node:
                import rclpy
                rclpy.spin(self.tf_node)
        except Exception:
            pass

    def _map_spin_loop(self):
        try:
            if hasattr(self, 'map_executor') and self.map_executor:
                self.map_executor.spin()
            elif hasattr(self, 'map_node') and self.map_node:
                import rclpy
                rclpy.spin(self.map_node)
        except Exception:
            pass

    def _priority_spin_loop(self):
        try:
            if hasattr(self, 'priority_executor') and self.priority_executor:
                self.priority_executor.spin()
            elif hasattr(self, 'priority_node') and self.priority_node:
                import rclpy
                rclpy.spin(self.priority_node)
        except Exception:
            pass

    def _lidar_spin_loop(self):
        try:
            if hasattr(self, 'lidar_executor') and self.lidar_executor:
                self.lidar_executor.spin()
            elif hasattr(self, 'lidar_node') and self.lidar_node:
                import rclpy
                rclpy.spin(self.lidar_node)
        except Exception:
            pass

    def _compressed_spin_loop(self):
        try:
            if hasattr(self, 'compressed_executor') and self.compressed_executor:
                self.compressed_executor.spin()
            elif hasattr(self, 'compressed_node') and self.compressed_node:
                import rclpy
                rclpy.spin(self.compressed_node)
        except Exception:
            pass

    def _handle_ros_message(self, topic_name, msg):
        try:
            payload_bytes = bytes(msg) if isinstance(msg, (bytes, bytearray, memoryview)) else self.serialize_message(msg)
            self.on_ros_msg_cb(topic_name, payload_bytes)
        except Exception as ex:
            print(f"[CAPTURE ERROR] Failed to capture {topic_name}: {ex}")

    def refresh_subscriber(self, target_topic: str):
        """Momentarily destroys and recreates the subscriber to stimulate ROS 2 TRANSIENT_LOCAL publishers (like RTAB-Map MapsManager) to reset their latched state and re-emit data."""
        if not self.node or target_topic not in self.subscribers:
            return
        if not hasattr(self, '_refreshing_topics'):
            self._refreshing_topics = set()
        if target_topic in self._refreshing_topics:
            return
        self._refreshing_topics.add(target_topic)

        sub = self.subscribers.pop(target_topic, None)
        if sub:
            try:
                self.node.destroy_subscription(sub)
            except Exception:
                pass

        def _recreate():
            time.sleep(0.25)
            try:
                if not self.node:
                    return
                from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy, DurabilityPolicy
                is_transform_sub = target_topic in ("/tf", "/tf_static") or target_topic.endswith("/tf") or target_topic.endswith("/tf_static")
                is_latched_sub = any(k in target_topic for k in ["robot_description", "tf_static", "map_metadata"]) or is_2d_occupancy_grid_topic(target_topic) or is_rtabmap_3d_cloud_topic(target_topic)
                sub_durability = DurabilityPolicy.TRANSIENT_LOCAL if is_latched_sub else DurabilityPolicy.VOLATILE
                sub_reliability = ReliabilityPolicy.RELIABLE if (is_transform_sub or is_latched_sub or is_priority_control_topic(target_topic)) else ReliabilityPolicy.BEST_EFFORT
                sub_depth = 5 if (is_2d_occupancy_grid_topic(target_topic) or is_rtabmap_3d_cloud_topic(target_topic)) else 30
                sub_qos = QoSProfile(depth=sub_depth, reliability=sub_reliability, durability=sub_durability, history=HistoryPolicy.KEEP_LAST)
                if is_transform_sub and hasattr(self, 'tf_node') and self.tf_node:
                    sub_node = self.tf_node
                elif is_raw_lidar_pointcloud_topic(target_topic) and hasattr(self, 'lidar_node') and self.lidar_node:
                    sub_node = self.lidar_node
                elif is_latched_sub and hasattr(self, 'map_node') and self.map_node:
                    sub_node = self.map_node
                elif is_priority_control_topic(target_topic) and hasattr(self, 'priority_node') and self.priority_node:
                    sub_node = self.priority_node
                else:
                    sub_node = self.node

                type_str = "sensor_msgs/msg/PointCloud2" if is_rtabmap_3d_cloud_topic(target_topic) else "std_msgs/msg/String"
                if hasattr(self, 'registry') and self.registry:
                    for t_name, t_info in self.registry.all_topics().items():
                        if target_topic == t_name or target_topic.endswith(t_name):
                            type_str = t_info.get("type", type_str)
                            break
                msg_class = get_message_class(type_str)
                new_sub = sub_node.create_subscription(
                    msg_class,
                    target_topic,
                    lambda msg: self._handle_ros_message(target_topic, msg),
                    sub_qos
                )
                self.subscribers[target_topic] = new_sub
            except Exception:
                pass
            finally:
                if hasattr(self, '_refreshing_topics'):
                    self._refreshing_topics.discard(target_topic)

        Thread(target=_recreate, daemon=True).start()



class MeshNode:

    #####################################################################

    def __init__(self):

        print()
        print("============================================================")
        print("Mesh Control Plane (Real-Time Dynamic Rate & Dual Role Governance)")
        print("============================================================")
        print()

        self.running = True
        self.my_ip = self._detect_local_ip()
        while not self.my_ip or not self.my_ip.startswith("192.168.3."):
            print("[NETWORK WAITING] Waiting for 192.168.3.x Mesh Network interface to become active... (data held/discarded)")
            time.sleep(0.25)
            self.my_ip = self._detect_local_ip()

        self.republished_hashes = {}  # payload_hash -> monotonic_expiry
        self.republished_lock = Lock()

        #
        # Real-time Bandwidth & Dual Tx/Rx Role Monitor
        #

        self.bw_monitor = RealtimeBandwidthMonitor(window_size_sec=3.5)
        self.scheduler_logger = SchedulerLogger(log_dir="logs")

        #
        # Transport Sessions
        #

        self.peer = ZenohSession(PEER_CONFIG)
        self.forward_session = ZenohSession(PEER_CONFIG)

        self.peer.connect()
        self.forward_session.connect()

        #
        # Key Mapper
        #

        self.mapper = KeyMapper()

        #
        # Topic Registry
        #

        my_dev_ns = get_device_namespace(self.my_ip)
        self.my_dev_ns = my_dev_ns
        self.registry = TopicRegistry()
        self._sorted_topic_keys = sorted(self.registry.all_topics().keys(), key=len, reverse=True)
        self._last_demand_log = {}
        self.registry.print_topics()
        self.ros_bridge = ROSPublisherBridge(self.registry, device_ns=my_dev_ns)

        #
        # Configuration
        #

        self.config_mgr = ConfigManager()
        self.config_mgr.load()
        mesh_cfg = self.config_mgr.get("mesh")
        sched_cfg = mesh_cfg.get("scheduler", {})

        self.max_bandwidth = float(sched_cfg.get("maximum_bandwidth_mbps", 600.0))
        self.loss_tolerance = float(sched_cfg.get("packet_loss_tolerance_percent", 5.0))
        self.hysteresis = float(sched_cfg.get("hysteresis_percent", 2.0))
        self.dwell_seconds = float(sched_cfg.get("shedding_dwell_seconds", 20.0))
        self.recovery_dwell_seconds = float(sched_cfg.get("recovery_dwell_seconds", 5.0))

        #
        # Scheduler & Congestion Controller
        #

        self.scheduler = BandwidthScheduler(self.registry)
        self.scheduler.available_bandwidth = self.max_bandwidth

        self.congestion = CongestionController(
            tolerance_percent=self.loss_tolerance,
            hysteresis_percent=self.hysteresis,
            dwell_seconds=self.dwell_seconds,
            recovery_dwell_seconds=self.recovery_dwell_seconds
        )

        self.scheduler.schedule()
        self.scheduler.print_schedule()

        print(f"Packet Loss Tolerance Limit: {self.loss_tolerance:.1f} %")
        print()

        #
        # Web Dashboard Telemetry Server (Automatic Mode & Live Instance Linking)
        #

        try:
            DATA_PROVIDER.attach_components(self.registry, self.scheduler, self.congestion, self.my_ip, forward_session=self.forward_session)
            DATA_PROVIDER.record_node_activity(self.my_ip)
            start_dashboard_background(host="0.0.0.0", port=8080)
            print("[INFO] Web Dashboard Portal active at http://0.0.0.0:8080")
        except Exception as e:
            print(f"[WARNING] Web Dashboard failed to start: {e}")

        #
        # Admission Controller
        #

        self.admission = AdmissionController(
            self.scheduler
        )

        #
        # Forwarding Engine
        #

        self.forwarding = ForwardingEngine(
            self.forward_session,
            my_ip=self.my_ip,
            device_ns=my_dev_ns
        )

        #
        # Topic Receiver (Automatic Subscription to filtered/** and local ROS topics)
        #

        self.receiver = TopicReceiver(
            self.peer,
            self.registry,
            self.callback
        )

        self.receiver.start()

        # In-memory payload cache for latched state topics (/tf_static, /robot_description, etc.)
        self.latched_payload_cache = {}
        self._tf_static_transforms_by_key = {}
        self.active_demand_subs = {}
        self.chunk_reassembler = ChunkReassembler()

        self.ros_sub_bridge = ROSSubscriberBridge(self.registry, self.on_local_ros_message, node=None, device_ns=my_dev_ns)

        # Pre-declare permanent Zenoh subscriptions for system transform infrastructure (/tf, /tf_static),
        # latched state topics, and Priority-1 heartbeat/health aliveness topics at startup.
        latched_keys_to_sub = [
            "filtered/55/tf", "filtered/55/tf_static", "filtered/55/robot_description",
            "filtered/55/map", "filtered/55/map_metadata", "filtered/55/rtabmap/map",
        ]
        # Only subscribe to global unnamespaced 3D cloud & heartbeat keys on non-UGV stations (e.g. GCS)
        # so UGVs never self-match their own Zenoh publishers.
        if not my_dev_ns or not my_dev_ns.startswith("ugv_"):
            latched_keys_to_sub.extend([
                "filtered/55/rtabmap/cloud_obstacles", "filtered/55/rtabmap/cloud_map",
                "filtered/55/rtabmap/cloud_ground", "filtered/55/rtabmap/octomap_grid"
            ])
        for dev_ns in IP_TO_NAMESPACE.values():
            if my_dev_ns and dev_ns == my_dev_ns:
                continue  # NEVER pre-subscribe to own device namespace on Zenoh (prevents false matching_status & echo)
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/tf")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/tf_static")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/robot_description")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/map")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/map_metadata")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/rtabmap/map")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/rtabmap/cloud_obstacles")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/rtabmap/cloud_map")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/rtabmap/cloud_ground")
            latched_keys_to_sub.append(f"filtered/55/{dev_ns}/rtabmap/octomap_grid")
            # Pre-subscribe to remote fleet heartbeat/health topics on non-UGV stations (e.g. GCS)
            if not my_dev_ns or not my_dev_ns.startswith("ugv_"):
                for t_name in self.registry.all_topics().keys():
                    if is_heartbeat_or_health_topic(t_name):
                        t_clean = t_name if t_name.startswith("/") else "/" + t_name
                        k_hb = f"filtered/55/{dev_ns}{t_clean}"
                        if k_hb not in latched_keys_to_sub:
                            latched_keys_to_sub.append(k_hb)
                for hb_std in ["/heart_beat", "/camera/heartbeat", "/motor/heartbeat", "/front_camera/heartbeat", "/back_camera/heartbeat", "/left_camera/heartbeat", "/right_camera/heartbeat", "/lidar_2d/heartbeat", "/lidar_3d/heartbeat", "/imu/heartbeat", "/sensor_health_status"]:
                    k_hb = f"filtered/55/{dev_ns}{hb_std}"
                    if k_hb not in latched_keys_to_sub:
                        latched_keys_to_sub.append(k_hb)

        for zk in latched_keys_to_sub:
            try:
                zsub = self.peer.subscribe(zk, self.callback)
                self.active_demand_subs[zk] = zsub
                print(f"[INFO] Pre-subscribed latched Zenoh key: {zk}")
            except Exception:
                pass

        #
        # Start Demand-Driven Interest Subscriber Monitor Thread
        #

        self.demand_thread = Thread(target=self._demand_monitor_loop, daemon=True)
        self.demand_thread.start()

        #
        # Start 1 Hz Control Plane Application Heartbeat Thread
        #

        self.heartbeat_thread = Thread(target=self._heartbeat_loop, daemon=True)
        self.heartbeat_thread.start()

        #
        # Start 0.5 Hz Zenoh Control Plane WiFi Radio Telemetry Thread
        #

        self.wifi_telemetry_thread = Thread(target=self._wifi_telemetry_loop, daemon=True)
        self.wifi_telemetry_thread.start()

    def _mark_payload_republished(self, payload_bytes, ttl_sec=4.0, ros_topic=None):
        if not payload_bytes:
            return
        payload_hash = hashlib.md5(payload_bytes[:64]).digest()
        keys_to_mark = []
        if ros_topic:
            keys_to_mark.append((ros_topic, payload_hash))
            clean = ros_topic.lstrip("/")
            for dev_prefix in ["ugv_", "gcs_"]:
                if clean.startswith(dev_prefix) and "/" in clean:
                    base_var = "/" + clean.split("/", 1)[1]
                    keys_to_mark.append((base_var, payload_hash))
                    break
        else:
            keys_to_mark.append((None, payload_hash))
        with self.republished_lock:
            now = time.monotonic()
            for k in keys_to_mark:
                self.republished_hashes[k] = now + ttl_sec
            if len(self.republished_hashes) > 4000:
                self.republished_hashes = {h: exp for h, exp in self.republished_hashes.items() if exp > now}

    def _is_payload_republished(self, payload_bytes, ros_topic=None):
        if not payload_bytes:
            return False
        payload_hash = hashlib.md5(payload_bytes[:64]).digest()
        with self.republished_lock:
            now = time.monotonic()
            if ros_topic:
                if self.republished_hashes.get((ros_topic, payload_hash), 0.0) > now:
                    return True
                # Never match local device-namespaced topics against global hashes
                if getattr(self, 'my_dev_ns', None) and ros_topic.startswith(f"/{self.my_dev_ns}/"):
                    return False
            exp = self.republished_hashes.get((None, payload_hash), 0.0)
            return exp > now

    #####################################################################

    def _detect_local_ip(self):
        """Dynamically detects local physical wireless mesh network interface IP based on configured subnet prefix in config/mesh.yaml."""
        subnet_prefix = "192.168.3."
        try:
            from utils.config_manager import ConfigManager
            cm = ConfigManager()
            cm.load()
            net_cfg = (cm.get("mesh") or {}).get("network", {})
            subnet_prefix = net_cfg.get("mesh_subnet_prefix", "192.168.3.")
        except Exception:
            pass

        gateway_target = subnet_prefix + "1" if subnet_prefix.endswith(".") else subnet_prefix + ".1"

        # 1. Try ip route get to gateway target
        try:
            res = subprocess.run(["ip", "route", "get", gateway_target], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0:
                tokens = res.stdout.split()
                if "src" in tokens:
                    idx = tokens.index("src")
                    if idx + 1 < len(tokens):
                        candidate = tokens[idx + 1]
                        if candidate.startswith(subnet_prefix):
                            return candidate
        except Exception:
            pass

        # 2. Try hostname -I interface list
        try:
            res = subprocess.run(["hostname", "-I"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0:
                for ip in res.stdout.strip().split():
                    if ip.startswith(subnet_prefix):
                        return ip
        except Exception:
            pass

        # 3. Try UDP socket connection probe
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((gateway_target, 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and ip.startswith(subnet_prefix):
                return ip
        except Exception:
            pass

        return None

    #####################################################################

    def _heartbeat_loop(self):
        """Sends a periodic 1 Hz control plane application heartbeat and loss feedback to peer nodes over Zenoh."""
        heartbeat_key = f"filtered/_mesh_heartbeat/{self.my_ip}"
        import struct
        import json
        hb_tick = 0
        while self.running:
            try:
                max_loss = self.bw_monitor.get_max_loss_percent()
                local_node = next((n for n in DATA_PROVIDER.nodes if n["ip"] == self.my_ip), None)
                hb_payload = json.dumps({
                    "sender_ip": self.my_ip,
                    "timestamp": time.time(),
                    "max_loss": float(max_loss),
                    "peers": getattr(DATA_PROVIDER, "local_hw_peers", None) or [],
                    "wifi_details": local_node.get("wifi_details") if local_node else None
                }).encode("utf-8")
                self.forward_session.session.put(heartbeat_key, hb_payload)

                hb_tick += 1
                if hb_tick % 3 == 0 and hasattr(self, 'latched_payload_cache'):
                    for cached_topic, (c_payload, c_origin) in list(self.latched_payload_cache.items()):
                        # Strict safeguard: Never rebroadcast dynamic transform topics (/tf) from cache to prevent TF_OLD_DATA
                        if any(k in cached_topic for k in ["/tf", "tf"]) and "tf_static" not in cached_topic:
                            continue
                        # Strict safeguard: Never rebroadcast high-volume 3D point cloud or compressed latched topics from periodic cache to prevent bandwidth saturation
                        if is_rtabmap_3d_cloud_topic(cached_topic) or is_compressed_latched_topic(cached_topic):
                            continue
                        try:
                            self._mark_payload_republished(c_payload, ttl_sec=4.0)
                            # Only publish cached message into local ROS if it originated from a REMOTE node (never echo local node's own cache)
                            if self.ros_bridge and c_origin != self.my_ip:
                                self.ros_bridge.publish_message(cached_topic, c_payload, origin_ip=c_origin)
                            if c_origin == self.my_ip and hasattr(self, 'forward_session') and self.forward_session and self.forward_session.session:
                                clean_t = cached_topic.lstrip("/")
                                dev_prefix = self.my_dev_ns
                                for d in IP_TO_NAMESPACE.values():
                                    if clean_t.startswith(f"{d}/"):
                                        clean_t = clean_t[len(d)+1:]
                                        dev_prefix = d
                                        break
                                ns_key = f"filtered/55/{dev_prefix}/{clean_t}"
                                global_key = f"filtered/55/{clean_t}"
                                target_keys = [ns_key, global_key]
                                if is_2d_occupancy_grid_topic(clean_t):
                                    for k_m in [
                                        f"filtered/55/{dev_prefix}/map",
                                        "filtered/55/map",
                                        f"filtered/55/{dev_prefix}/rtabmap/map",
                                        "filtered/55/rtabmap/map",
                                    ]:
                                        if k_m not in target_keys:
                                            target_keys.append(k_m)
                                frames = MeshSample.encode_transport_frames(
                                    c_payload,
                                    chunk_threshold=MAP_CHUNK_THRESHOLD,
                                )
                                now_ts = time.time()
                                for idx, frame in enumerate(frames):
                                    packed_c = MeshSample.pack_payload(0, now_ts, frame, origin_ip=self.my_ip)
                                    for t_k in target_keys:
                                        self.forward_session.session.put(t_k, packed_c)
                                    if len(frames) > 1 and idx + 1 < len(frames):
                                        time.sleep(0.003)
                        except Exception:
                            pass
            except Exception:
                pass
            time.sleep(0.25)

    def _wifi_telemetry_loop(self):
        """Broadcasts local NetMetal AX WiFi radio status over Zenoh & ROS 2 on /mesh_wifi_telemetry every 2s."""
        wifi_key = f"filtered/_mesh_wifi_telemetry/{self.my_ip}"
        import json
        while self.running:
            try:
                local_node = next((n for n in DATA_PROVIDER.nodes if n["ip"] == self.my_ip), None)
                if local_node and local_node.get("wifi_details"):
                    payload_dict = {
                        "sender_ip": self.my_ip,
                        "timestamp": time.time(),
                        "wifi_details": local_node["wifi_details"]
                    }
                    json_str = json.dumps(payload_dict)
                    # 1. Publish to Zenoh Control Plane Transport
                    self.forward_session.session.put(wifi_key, json_str.encode("utf-8"))
                    # 2. Publish to Native ROS 2 Node Graph (/mesh_wifi_telemetry)
                    if getattr(self, "ros_bridge", None):
                        self.ros_bridge.publish_telemetry(json_str)

                    # 3. Broadcast local Peer Table summary over Control Plane Key
                    peer_table_key = f"filtered/_mesh_peer_table/{self.my_ip}"
                    local_hw_peers = getattr(DATA_PROVIDER, "local_hw_peers", None)
                    if local_hw_peers is not None:
                        peer_payload = json.dumps({
                            "sender_ip": self.my_ip,
                            "timestamp": time.time(),
                            "peers": local_hw_peers
                        })
                    else:
                        peer_nodes = DATA_PROVIDER.get_nodes()
                        peer_payload = json.dumps({
                            "sender_ip": self.my_ip,
                            "timestamp": time.time(),
                            "peers": {n["id"]: {"rssi": n.get("rssi", -65), "latency": n.get("latency", 5.0), "loss": n.get("loss", 0.0), "role": n.get("neighbor_role", "DISCOVERED_IDLE"), "score": n.get("link_score", 0.0)} for n in peer_nodes}
                        })
                    self.forward_session.session.put(peer_table_key, peer_payload.encode("utf-8"))
            except Exception:
                pass
            time.sleep(2.0)

    @staticmethod
    def _get_local_process_cmdlines():
        """Returns set of lowercased cmdlines and process names running locally on this machine."""
        cmds = set()
        try:
            for pid in os.listdir("/proc"):
                if pid.isdigit():
                    try:
                        with open(f"/proc/{pid}/cmdline", "rb") as f:
                            raw = f.read().decode("utf-8", errors="ignore").replace("\x00", " ").strip()
                            if raw:
                                cmds.add(raw.lower())
                    except Exception:
                        pass
        except Exception:
            pass
        return cmds

    def _is_local_subscriber(self, s_name: str, s_ns: str, local_cmds: set) -> bool:
        """Determines if a ROS 2 subscriber belongs to or is executing on this local machine."""
        if s_ns and hasattr(self, 'my_dev_ns') and self.my_dev_ns and s_ns == self.my_dev_ns:
            return True
        if hasattr(self, 'my_dev_ns') and self.my_dev_ns and s_name.startswith(self.my_dev_ns):
            return True

        s_lower = s_name.lower()
        for cmd in local_cmds:
            if s_lower in cmd:
                return True
            if "_ros2cli_" in s_lower and "ros2" in cmd:
                return True
            if "transform_listener_impl_" in s_lower and any(t in cmd for t in ["rviz", "tf2", "echo", "nav2", "slam"]):
                return True
        return False

    def _trigger_rtabmap_publish_map(self, dev_ns: str):
        """Asynchronously requests RTAB-Map to assemble and publish the 2D occupancy grid map upon initial demand."""
        if not dev_ns or not dev_ns.startswith("ugv_"):
            return
        # Never trigger publish_map on the local node itself; RTAB-Map publishes continuously on the robot!
        if hasattr(self, 'my_dev_ns') and self.my_dev_ns == dev_ns:
            return

        # Trigger ONLY ONCE per device namespace on initial demand, eliminating periodic 8-second map shaking / smearing!
        if not hasattr(self, '_map_publish_triggered'):
            self._map_publish_triggered = set()
        if dev_ns in self._map_publish_triggered:
            return
        self._map_publish_triggered.add(dev_ns)

        if not hasattr(self, '_rtabmap_srv_clients'):
            self._rtabmap_srv_clients = {}

        if not self.ros_bridge or not self.ros_bridge.node:
            return

        node = self.ros_bridge.node
        try:
            from rtabmap_msgs.srv import PublishMap
        except ImportError:
            return

        candidate_services = [
            f"/{dev_ns}/rtabmap/rtabmap/publish_map",
            f"/{dev_ns}/rtabmap/publish_map",
            "/rtabmap/rtabmap/publish_map",
            "/rtabmap/publish_map",
        ]

        for srv_name in candidate_services:
            if srv_name not in self._rtabmap_srv_clients:
                self._rtabmap_srv_clients[srv_name] = node.create_client(PublishMap, srv_name)
            client = self._rtabmap_srv_clients[srv_name]
            if client.service_is_ready():
                try:
                    req = PublishMap.Request()
                    req.global_map = True
                    req.optimized = True  # MUST be True: optimized pose graph matches live TF tree without smearing/shake
                    req.graph_only = False
                    client.call_async(req)
                    print(f"[RTAB-MAP] Initial 2D occupancy grid requested via {srv_name} (optimized=True)")
                except Exception:
                    pass
                break

    def _ensure_rtabmap_continuous_map(self, dev_ns: str):
        """Ensures RTAB-Map parameter 'map_always_update' is enabled on the target UGV robot."""
        if not dev_ns or not dev_ns.startswith("ugv_"):
            return
        now = time.time()
        if not hasattr(self, '_last_param_check_time'):
            self._last_param_check_time = {}
        if now - self._last_param_check_time.get(dev_ns, 0) < 30.0:
            return
        self._last_param_check_time[dev_ns] = now

        if not hasattr(self, '_rtabmap_param_clients'):
            self._rtabmap_param_clients = {}

        if not self.ros_bridge or not self.ros_bridge.node:
            return

        node = self.ros_bridge.node
        try:
            from rcl_interfaces.srv import SetParameters
            from rcl_interfaces.msg import Parameter, ParameterType, ParameterValue
        except ImportError:
            return

        candidate_services = [
            f"/{dev_ns}/rtabmap/rtabmap/set_parameters",
            f"/{dev_ns}/rtabmap/set_parameters",
            "/rtabmap/rtabmap/set_parameters",
            "/rtabmap/set_parameters",
        ]

        for srv_name in candidate_services:
            if srv_name not in self._rtabmap_param_clients:
                self._rtabmap_param_clients[srv_name] = node.create_client(SetParameters, srv_name)
            client = self._rtabmap_param_clients[srv_name]
            if client.service_is_ready():
                try:
                    req = SetParameters.Request()
                    p = Parameter()
                    p.name = 'map_always_update'
                    p.value = ParameterValue(type=ParameterType.PARAMETER_BOOL, bool_value=True)
                    req.parameters = [p]
                    client.call_async(req)
                except Exception:
                    pass
                break

    def _demand_monitor_loop(self):
        """Monitors local ROS 2 node graph for EXTERNAL subscriber interest (RViz2, ros2 topic echo) and dynamically declares/undeclares Zenoh subscribers on demand for active enabled fleet devices."""
        enabled_namespaces = set(IP_TO_NAMESPACE.values())
        last_cfg_refresh = 0.0
        cached_proc_cmds = set()
        last_proc_refresh = 0.0
        while self.running:
            try:
                now_mono = time.monotonic()
                if now_mono - last_cfg_refresh >= 2.0:
                    last_cfg_refresh = now_mono
                    try:
                        from utils.config_manager import ConfigManager
                        cm = ConfigManager()
                        f_cfg = cm.get_failover() or {}
                        d_nodes = f_cfg.get("failover", {}).get("device_nodes", {})
                        if d_nodes:
                            active_ns = set()
                            for d_info in d_nodes.values():
                                if isinstance(d_info, dict) and d_info.get("enabled", True):
                                    h_ip = d_info.get("host_ip")
                                    if h_ip and h_ip in IP_TO_NAMESPACE:
                                        active_ns.add(IP_TO_NAMESPACE[h_ip])
                            if active_ns:
                                enabled_namespaces = active_ns
                    except Exception:
                        pass

                if self.ros_bridge and self.ros_bridge.node:
                    node = self.ros_bridge.node
                    if now_mono - last_proc_refresh >= 0.5:
                        cached_proc_cmds = self._get_local_process_cmdlines()
                        last_proc_refresh = now_mono
                    local_proc_cmds = cached_proc_cmds
                    try:
                        active_topic_set = {t for t, _ in node.get_topic_names_and_types()}
                    except Exception:
                        active_topic_set = None

                    IGNORED_SYSTEM_SUBS = {
                        "ugv_hardware_monitor", "sensor_health_monitor", "fastlio_mapping",
                        "rgbd_odometry", "ekf_filter_node", "encoder_odom_node",
                        "robot_state_publisher", "sick_scansegment_xd", "sick_scan",
                        "xsens_mti_node", "lslidar_driver_node", "camera_node",
                        "rtabmap", "rtabmap_viz", "rtabmap_sync", "rgbd_sync",
                        "descriptor_sharing_node", "slam_toolbox", "cartographer_node",
                        "amcl", "controller_server", "planner_server", "bt_navigator",
                        "behavior_server", "smoother_server", "waypoint_follower"
                    }

                    has_map_demand = False
                    map_demand_targets = set()

                    for topic_cfg in self.registry.all_topics().values():
                        base_topic = topic_cfg["name"]
                        is_sys = self.registry.is_system_topic(base_topic)
                        if is_sys:
                            b_clean = base_topic if base_topic.startswith("/") else "/" + base_topic
                            target_topics = [b_clean]
                            for dev_ns in enabled_namespaces:
                                target_topics.append(f"/{dev_ns}{b_clean}")
                        else:
                            b_clean = base_topic if base_topic.startswith("/") else "/" + base_topic
                            target_topics = [b_clean]
                            for dev_ns in enabled_namespaces:
                                target_topics.append(f"/{dev_ns}{b_clean}")
                            if is_2d_occupancy_grid_topic(b_clean):
                                if "/map" not in target_topics:
                                    target_topics.append("/map")
                                for dev_ns in enabled_namespaces:
                                    ns_map = f"/{dev_ns}/map"
                                    if ns_map not in target_topics:
                                        target_topics.append(ns_map)
                            if is_rtabmap_3d_cloud_topic(b_clean):
                                for c_base in ["/rtabmap/cloud_obstacles", "/rtabmap/cloud_map", "/rtabmap/cloud_ground", "/rtabmap/octomap_grid"]:
                                    if c_base not in target_topics:
                                        target_topics.append(c_base)
                                    for dev_ns in enabled_namespaces:
                                        ns_c = f"/{dev_ns}{c_base}"
                                        if ns_c not in target_topics:
                                            target_topics.append(ns_c)

                        for ns_topic in target_topics:
                            zenoh_key = f"filtered/55/{ns_topic.lstrip('/')}"
                            # Extract target device namespace if topic targets another fleet entity
                            target_dev_ns = None
                            clean_target = ns_topic.lstrip("/")
                            for dev_prefix in ["ugv_", "gcs_"]:
                                if clean_target.startswith(dev_prefix):
                                    target_dev_ns = clean_target.split("/", 1)[0]
                                    break

                            # Never subscribe on Zenoh to our own local device namespace; local UGV nodes
                            # (e.g. compress_ugv_01_main_sensors) must never trigger self-subscribed mesh floods.
                            if target_dev_ns and getattr(self, 'my_dev_ns', None) and target_dev_ns == self.my_dev_ns:
                                if zenoh_key in self.active_demand_subs:
                                    old_sub = self.active_demand_subs.pop(zenoh_key)
                                    try:
                                        old_sub.undeclare()
                                    except Exception:
                                        pass
                                continue

                            if active_topic_set is not None and ns_topic not in active_topic_set and zenoh_key not in self.active_demand_subs:
                                continue

                            all_subs = node.get_subscriptions_info_by_topic(ns_topic)
                            external_subs = []
                            for s in all_subs:
                                s_name = s.node_name
                                s_ns = (s.node_namespace or "").strip("/")
                                if s_name.startswith("mesh_control_plane") or s_name.startswith("_mesh_"):
                                    continue
                                if s_name in IGNORED_SYSTEM_SUBS or s_name.startswith("launch_ros_") or s_name.startswith("compress_"):
                                    continue
                                if s_name.startswith("rtabmap") or s_name.startswith("descriptor_sharing"):
                                    continue
                                if s_name.startswith("transform_listener_impl_") and not (ns_topic == "/tf" or ns_topic.endswith("/tf")):
                                    continue
                                is_local_sub = self._is_local_subscriber(s_name, s_ns, local_proc_cmds)
                                if s_ns and hasattr(self, 'my_dev_ns') and self.my_dev_ns and s_ns != self.my_dev_ns:
                                    if s_ns.startswith("ugv_"):
                                        continue
                                    # Allow local GCS nodes using unpadded namespace aliases (e.g. /gcs_1/swarm_decompressor on gcs_01)
                                    # only if verified running locally on this host; reject remote GCS subscribers.
                                    if s_ns.startswith("gcs_") and not is_local_sub:
                                        continue

                                # If topic targets a remote device, reject subscribers belonging to that target or not running locally
                                if target_dev_ns and hasattr(self, 'my_dev_ns') and self.my_dev_ns and target_dev_ns != self.my_dev_ns:
                                    if s_ns == target_dev_ns or s_name.startswith(target_dev_ns):
                                        continue
                                    if not is_local_sub:
                                        continue

                                external_subs.append(s)

                            sub_count = len(external_subs)

                            if sub_count > 0:
                                if zenoh_key not in self.active_demand_subs:
                                    zenoh_sub = self.peer.subscribe(zenoh_key, self.callback)
                                    self.active_demand_subs[zenoh_key] = zenoh_sub
                                    print(f"[DEMAND ACTIVE] Subscribed to {zenoh_key} (External ROS 2 Subs: {[s.node_name for s in external_subs]})")
                                if is_2d_occupancy_grid_topic(ns_topic) or is_rtabmap_3d_cloud_topic(ns_topic):
                                    if target_dev_ns:
                                        map_demand_targets.add(target_dev_ns)
                                    else:
                                        has_map_demand = True
                                if (is_rtabmap_3d_cloud_topic(ns_topic) or is_compressed_latched_topic(ns_topic)) and target_dev_ns and target_dev_ns != getattr(self, 'my_dev_ns', None):
                                    if not hasattr(self, '_last_cloud_sub_counts'):
                                        self._last_cloud_sub_counts = {}
                                    if not hasattr(self, '_last_latched_sync_req_time'):
                                        self._last_latched_sync_req_time = {}
                                    prev_cnt = self._last_cloud_sub_counts.get(ns_topic, 0)
                                    self._last_cloud_sub_counts[ns_topic] = sub_count
                                    missing_cache = ns_topic not in getattr(self, 'latched_payload_cache', {})
                                    now_req = time.time()
                                    if (missing_cache or sub_count > prev_cnt) and (now_req - self._last_latched_sync_req_time.get(target_dev_ns, 0.0) >= 3.0):
                                        self._last_latched_sync_req_time[target_dev_ns] = now_req
                                        try:
                                            self.forward_session.session.put(f"filtered/_mesh_latched_sync/{target_dev_ns}", b"sync")
                                            print(f"[LATCHED SYNC REQ] Requested cached 3D cloud from {target_dev_ns} for {ns_topic}")
                                        except Exception:
                                            pass
                            else:
                                if (is_rtabmap_3d_cloud_topic(ns_topic) or is_compressed_latched_topic(ns_topic)) and hasattr(self, '_last_cloud_sub_counts'):
                                    self._last_cloud_sub_counts[ns_topic] = 0
                                is_latched = any(k in zenoh_key for k in ["robot_description", "tf_static", "tf", "map_metadata"]) or is_2d_occupancy_grid_topic(zenoh_key) or is_rtabmap_3d_cloud_topic(zenoh_key) or is_compressed_latched_topic(zenoh_key) or is_heartbeat_or_health_topic(zenoh_key)
                                if not is_latched and zenoh_key in self.active_demand_subs:
                                    zenoh_sub = self.active_demand_subs.pop(zenoh_key)
                                    try:
                                        zenoh_sub.undeclare()
                                    except Exception:
                                        pass
                                    print(f"[DEMAND PAUSED] Undeclared {zenoh_key} (0 External ROS 2 Subscribers)")

                    # Auto-refresh RTAB-Map 2D occupancy grid when external subscribers demand map visualization on remote GCS
                    if has_map_demand:
                        for d_ns in enabled_namespaces:
                            if d_ns.startswith("ugv_") and d_ns != getattr(self, 'my_dev_ns', None):
                                self._trigger_rtabmap_publish_map(d_ns)
                                self._ensure_rtabmap_continuous_map(d_ns)
                    elif map_demand_targets:
                        for d_ns in map_demand_targets:
                            if d_ns.startswith("ugv_") and d_ns != getattr(self, 'my_dev_ns', None):
                                self._trigger_rtabmap_publish_map(d_ns)
                                self._ensure_rtabmap_continuous_map(d_ns)
                    else:
                        if hasattr(self, '_map_publish_triggered'):
                            self._map_publish_triggered.clear()

                    # Headless RTAB-Map 3D Obstacle Cloud Latched Demand Delivery:
                    # When executing on a UGV robot and remote demand appears (e.g. GCS joins the mesh),
                    # immediately deliver any cached 3D clouds ONCE onto the single device-namespaced Zenoh key.
                    # Live updates stream continuously from the dedicated isolated ROS 2 map_node without ever
                    # destroying/recreating local ROS 2 subscriptions.
                    if hasattr(self, 'my_dev_ns') and self.my_dev_ns and self.my_dev_ns.startswith("ugv_"):
                        cloud_top = f"/{self.my_dev_ns}/rtabmap/cloud_obstacles"
                        has_remote_sub = hasattr(self.forwarding, "has_subscribers") and self.forwarding.has_subscribers(cloud_top)
                        if not hasattr(self, '_remote_cloud_demanded'):
                            self._remote_cloud_demanded = False

                        if has_remote_sub:
                            if not self._remote_cloud_demanded:
                                self._remote_cloud_demanded = True
                                self._deliver_cached_3d_clouds("DEMAND ACTIVE")
                        else:
                            if self._remote_cloud_demanded:
                                self._remote_cloud_demanded = False
            except Exception:
                pass
            time.sleep(0.25)

    def _cache_latched_payload(self, cache_key: str, payload_bytes: bytes, origin_ip: str) -> bytes:
        """Cache latched payloads; merge /tf_static TFMessage links so multi-node static transforms do not overwrite each other."""
        if not hasattr(self, 'latched_payload_cache'):
            self.latched_payload_cache = {}
        is_tf_static = cache_key == "/tf_static" or cache_key.endswith("/tf_static")
        if is_tf_static:
            try:
                from rclpy.serialization import deserialize_message, serialize_message
                from tf2_msgs.msg import TFMessage

                msg = deserialize_message(payload_bytes, TFMessage)
                if hasattr(msg, "transforms") and msg.transforms:
                    tf_map = getattr(self, "_tf_static_transforms_by_key", None)
                    if tf_map is None:
                        tf_map = {}
                        self._tf_static_transforms_by_key = tf_map
                    key_map = tf_map.setdefault(cache_key, {})
                    for tr in msg.transforms:
                        key_map[(tr.header.frame_id, tr.child_frame_id)] = tr
                    merged_msg = TFMessage(transforms=list(key_map.values()))
                    merged_bytes = serialize_message(merged_msg)
                    self.latched_payload_cache[cache_key] = (merged_bytes, origin_ip)
                    return merged_bytes
            except Exception:
                pass
        self.latched_payload_cache[cache_key] = (payload_bytes, origin_ip)
        return payload_bytes

    def _deliver_cached_3d_clouds(self, reason: str = "LATCHED SYNC"):
        """Delivers latest locally-cached RTAB-Map 3D clouds ONCE onto the single device-namespaced Zenoh key."""
        if not getattr(self, 'my_dev_ns', None) or not getattr(self, 'forward_session', None) or not self.forward_session.session:
            return
        now_t = time.time()
        cache = getattr(self, 'latched_payload_cache', {})
        for c_base in ["cloud_obstacles", "cloud_map", "cloud_ground", "octomap_grid"]:
            for cand_k in [f"/{self.my_dev_ns}/rtabmap/{c_base}", f"/rtabmap/{c_base}"]:
                if cand_k in cache:
                    c_payload, c_origin = cache[cand_k]
                    if c_origin != self.my_ip:
                        continue
                    try:
                        out_key = f"filtered/55/{self.my_dev_ns}/rtabmap/{c_base}"
                        frames = MeshSample.encode_transport_frames(
                            c_payload,
                            chunk_threshold=MAP_CHUNK_THRESHOLD,
                        )
                        num_frames = len(frames)
                        for idx, frame in enumerate(frames):
                            packed_c = MeshSample.pack_payload(0, now_t, frame, origin_ip=self.my_ip)
                            self.forward_session.session.put(out_key, packed_c)
                            if num_frames > 1 and idx + 1 < num_frames:
                                time.sleep(0.003)
                        print(f"[{reason}] Delivered cached 3D cloud {out_key} ({len(c_payload)} B, {num_frames} frame(s)) to remote subscriber")
                    except Exception:
                        pass
                    break
        for comp_base in ["cloud_obstacles", "map"]:
            for cand_k in [f"/{self.my_dev_ns}/compressed/{comp_base}", f"/compressed/{comp_base}"]:
                if cand_k in cache:
                    c_payload, c_origin = cache[cand_k]
                    if c_origin != self.my_ip:
                        continue
                    try:
                        out_key = f"filtered/55/{self.my_dev_ns}/compressed/{comp_base}"
                        frames = MeshSample.encode_transport_frames(
                            c_payload,
                            chunk_threshold=MAP_CHUNK_THRESHOLD,
                        )
                        num_frames = len(frames)
                        for idx, frame in enumerate(frames):
                            packed_c = MeshSample.pack_payload(0, now_t, frame, origin_ip=self.my_ip)
                            self.forward_session.session.put(out_key, packed_c)
                            if num_frames > 1 and idx + 1 < num_frames:
                                time.sleep(0.003)
                        print(f"[{reason}] Delivered cached compressed map/cloud {out_key} ({len(c_payload)} B, {num_frames} frame(s)) to remote subscriber")
                    except Exception:
                        pass
                    break

    #####################################################################

    def callback(self, sample):

        key_str = str(sample.key_expr)
        payload_bytes = sample.payload.to_bytes()

        #
        # Handle Inter-Device Control Plane Samples (filtered/**) - Subscriber (Rx) Role
        #

        if key_str.startswith("filtered/"):
            # Check for Demand-Triggered Latched 3D Cloud Sync Request from Remote GCS/Peer
            if "_mesh_latched_sync/" in key_str:
                parts = key_str.split("_mesh_latched_sync/")
                if len(parts) > 1:
                    target_ns = parts[1].strip("/")
                    if target_ns and target_ns == getattr(self, 'my_dev_ns', None):
                        now_r = time.time()
                        if now_r - getattr(self, '_last_latched_sync_reply_time', 0.0) >= 2.0:
                            self._last_latched_sync_reply_time = now_r
                            self._deliver_cached_3d_clouds("LATCHED SYNC REPLY")
                return

            # Check for Application Control Plane WiFi Hardware Telemetry Broadcast
            if "_mesh_wifi_telemetry/" in key_str:
                import json
                try:
                    data = json.loads(payload_bytes.decode("utf-8"))
                    sender_ip = data.get("sender_ip")
                    wifi_details = data.get("wifi_details")
                    if sender_ip and wifi_details:
                        DATA_PROVIDER.update_remote_node_wifi(sender_ip, wifi_details)
                except Exception:
                    pass
                return

            # Check for Application Control Plane Hardware Peer Table Broadcast
            if "_mesh_peer_table/" in key_str:
                import json
                try:
                    data = json.loads(payload_bytes.decode("utf-8"))
                    sender_ip = data.get("sender_ip")
                    peers = data.get("peers")
                    if sender_ip and peers is not None:
                        DATA_PROVIDER.update_remote_peer_table(sender_ip, peers)
                except Exception:
                    pass
                return

            # Check for Time Sync Broadcast
            if "_mesh_time_sync/" in key_str:
                parts = key_str.split("_mesh_time_sync/")
                if len(parts) > 1:
                    sender_ip = parts[1]
                    if sender_ip != self.my_ip and sender_ip not in ["127.0.0.1", "localhost"]:
                        try:
                            import json
                            sync_data = json.loads(payload_bytes.decode("utf-8"))
                            master_time = float(sync_data.get("master_time", 0.0))
                            if master_time > 0:
                                print(f"[TIME SYNC] Received Zenoh time sync from {sender_ip}: {master_time}")
                                DATA_PROVIDER.apply_time_sync(
                                    master_time,
                                    sender_ip=sender_ip,
                                    sync_id=sync_data.get("sync_id"),
                                )
                        except Exception as e:
                            print(f"[TIME SYNC ERROR] Failed to process Zenoh time sync: {e}")
                return

            # Check for Application Control Plane Heartbeat & Peer Loss Feedback
            if "_mesh_heartbeat/" in key_str:
                parts = key_str.split("_mesh_heartbeat/")
                if len(parts) > 1:
                    sender_ip = parts[1]
                    try:
                        if payload_bytes.startswith(b"{"):
                            import json
                            hb_data = json.loads(payload_bytes.decode("utf-8"))
                            hb_ts = hb_data.get("timestamp")
                            DATA_PROVIDER.record_node_activity(sender_ip, remote_timestamp=hb_ts)
                            peer_loss = float(hb_data.get("max_loss", 0.0))
                            self.bw_monitor.record_peer_loss(sender_ip, peer_loss)

                            peers = hb_data.get("peers")
                            if peers is not None:
                                DATA_PROVIDER.update_remote_peer_table(sender_ip, peers)

                            wifi_details = hb_data.get("wifi_details")
                            if wifi_details is not None:
                                DATA_PROVIDER.update_remote_node_wifi(sender_ip, wifi_details)
                        elif len(payload_bytes) >= 4:
                            DATA_PROVIDER.record_node_activity(sender_ip)
                            import struct
                            peer_loss = struct.unpack("!f", payload_bytes[:4])[0]
                            self.bw_monitor.record_peer_loss(sender_ip, peer_loss)
                        else:
                            DATA_PROVIDER.record_node_activity(sender_ip)
                    except Exception:
                        DATA_PROVIDER.record_node_activity(sender_ip)
                return

            seq_num, timestamp, origin_ip, raw_payload = MeshSample.unpack_payload(payload_bytes)

            # Ignore local loopback (samples published by self) for Subscriber Rx rate calculation
            if origin_ip == self.my_ip or origin_ip in ["127.0.0.1", "localhost"]:
                return

            # Record remote node liveness only; do NOT compute clock offset from
            # sensor/data MeshSample timestamps (chunked/queued traffic adds seconds of lag).
            DATA_PROVIDER.record_node_activity(origin_ip)
            if not hasattr(self, "chunk_reassembler"):
                self.chunk_reassembler = ChunkReassembler()
            complete, full_payload = self.chunk_reassembler.process_frame(origin_ip, key_str, raw_payload)
            if not complete or full_payload is None:
                return
            raw_payload = full_payload

            ros_topic = self.mapper.zenoh_to_ros(key_str)
            if ros_topic:
                effective_seq = seq_num if seq_num > 0 else None
                self.bw_monitor.record_rx_sample(ros_topic, len(raw_payload), effective_seq, origin_id=origin_ip)
                is_latched = any(k in ros_topic for k in ["robot_description", "tf_static", "map_metadata"]) or is_2d_occupancy_grid_topic(ros_topic) or is_rtabmap_3d_cloud_topic(ros_topic) or is_compressed_latched_topic(ros_topic)
                if is_latched:
                    raw_payload = self._cache_latched_payload(ros_topic, raw_payload, origin_ip)

            # Re-publish original raw ROS 2 payload back onto local Zenoh session for local ROS subscribers
            local_key = key_str[len("filtered/"):]
            self._mark_payload_republished(raw_payload, ttl_sec=4.0, ros_topic=ros_topic)

            try:
                self.forward_session.session.put(local_key, raw_payload)
                if self.ros_bridge and ros_topic:
                    self.ros_bridge.publish_message(ros_topic, raw_payload, origin_ip=origin_ip)
            except Exception:
                pass

            print(f"[RECV MESH -> LOCAL ROS] {local_key} (From: {origin_ip}, Seq #{seq_num}, Bytes: {len(raw_payload)})")
            return

        #
        # Handle Local ROS Deployment Topics - Publisher (Tx) Role
        #

        ros_topic = self.mapper.zenoh_to_ros(key_str)
        if not ros_topic:
            return

        # Ignore local re-published samples received from mesh receiver or ROSPublisherBridge
        if self._is_payload_republished(payload_bytes, ros_topic=ros_topic):
            return

        if self.ros_bridge and self.ros_bridge.is_recently_republished(ros_topic, window_sec=1.0):
            return

        # Perform Rule 2 Admission Control verification against live scheduler allowed set
        mesh_sample = MeshSample(
            key=ros_topic,
            payload=payload_bytes,
            allowed=(ros_topic in self.scheduler.allowed_topics),
            priority=self.registry.get(ros_topic)["priority"] if self.registry.exists(ros_topic) else 5,
            sequence_number=seq_num,
            origin_ip=self.my_ip
        )

        if mesh_sample.allowed:
            is_hb = is_heartbeat_or_health_topic(ros_topic)
            if not is_hb and hasattr(self.forwarding, "has_subscribers") and not self.forwarding.has_subscribers(ros_topic):
                print(f"[DEMAND] {mesh_sample.key} (0 Remote Subscribers — Egress Skipped)")
            else:
                print(f"[ALLOW] {mesh_sample.key} (Seq #{seq_num}, Size: {len(payload_bytes)} B)")
                self.forwarding.forward(mesh_sample)
        else:
            print(f"[BLOCK ] {mesh_sample.key}")

    def on_local_ros_message(self, ros_topic, payload_bytes):
        # Ignore topics explicitly namespaced for other fleet devices
        if getattr(self, 'my_dev_ns', None):
            clean_in = ros_topic.lstrip("/")
            for dev_ns in IP_TO_NAMESPACE.values():
                if dev_ns != self.my_dev_ns and (clean_in == dev_ns or clean_in.startswith(f"{dev_ns}/")):
                    return

        # Ignore local re-published samples received from mesh receiver or ROSPublisherBridge
        if self._is_payload_republished(payload_bytes, ros_topic=ros_topic):
            return

        is_transform = ros_topic in ("/tf", "/tf_static") or ros_topic.endswith("/tf") or ros_topic.endswith("/tf_static")
        is_tf_static = ros_topic == "/tf_static" or ros_topic.endswith("/tf_static")
        if not is_transform and self.ros_bridge and self.ros_bridge.is_recently_republished(ros_topic, window_sec=1.0):
            return

        # Prevent echoing other robots' /tf and /tf_static transforms received globally back onto the mesh
        if is_transform and getattr(self, 'my_dev_ns', None):
            other_namespaces = [d for d in IP_TO_NAMESPACE.values() if d != self.my_dev_ns]
            if any((f"{d}/").encode("utf-8") in payload_bytes for d in other_namespaces):
                try:
                    from rclpy.serialization import deserialize_message, serialize_message
                    from tf2_msgs.msg import TFMessage
                    tf_msg = deserialize_message(payload_bytes, TFMessage)
                    remote_prefixes = tuple(f"{d}/" for d in other_namespaces) + tuple(f"/{d}/" for d in other_namespaces)
                    kept = [
                        tr for tr in getattr(tf_msg, "transforms", [])
                        if not (
                            (getattr(tr.header, "frame_id", "") or "").startswith(remote_prefixes)
                            or (getattr(tr, "child_frame_id", "") or "").startswith(remote_prefixes)
                        )
                    ]
                    if not kept:
                        return
                    if len(kept) != len(tf_msg.transforms):
                        tf_msg.transforms = kept
                        payload_bytes = serialize_message(tf_msg)
                except Exception:
                    pass
            if is_tf_static and self.ros_bridge and self.ros_bridge.is_recently_republished(ros_topic, window_sec=2.0):
                tf_digest = hashlib.md5(payload_bytes).digest()
                if getattr(self, "_last_local_tf_static_digest", None) == tf_digest:
                    return
                self._last_local_tf_static_digest = tf_digest
            elif is_tf_static:
                self._last_local_tf_static_digest = hashlib.md5(payload_bytes).digest()

        # Ground Control Station (GCS) protection filter:
        # A GCS station acts exclusively as a visualization (RViz2) and operator command portal.
        # GCS NEVER produces robot sensors (LiDAR, camera, scan, odom) or robot transforms (/tf, /tf_static).
        if hasattr(self, 'my_dev_ns') and self.my_dev_ns and self.my_dev_ns.startswith("gcs_"):
            ROBOT_TELEMETRY = (
                "/tf", "/tf_static", "/lidar_point_cloud", "/scan", "/scan_2d",
                "/camera", "/back_cam", "/front_cam", "/left_cam", "/right_cam",
                "/rtabmap", "/joint_states", "/odom", "/lidar3d_odom",
                "/cloud_obstacles", "/map", "/compressed"
            )
            if any(st in ros_topic for st in ROBOT_TELEMETRY):
                return

        base_topic = ros_topic
        if not self.registry.exists(base_topic):
            sorted_keys = getattr(self, '_sorted_topic_keys', None)
            if sorted_keys is None:
                sorted_keys = sorted(self.registry.all_topics().keys(), key=len, reverse=True)
                self._sorted_topic_keys = sorted_keys
            for t_name in sorted_keys:
                t_clean = t_name if t_name.startswith("/") else "/" + t_name
                if ros_topic == t_clean or ros_topic.endswith(t_clean):
                    base_topic = t_name
                    break

        # Note: Full lossless RTAB-Map 3D PointCloud2 payloads (including >2 MB clouds)
        # are preserved without point decimation or compression and transported losslessly
        # via raw chunked Zenoh frames in ForwardingEngine / ChunkReassembler.

        if is_rtabmap_3d_cloud_topic(ros_topic):
            self._last_local_cloud_rx_time = time.time()

        # Record Publisher (Tx) metrics for local ROS topic sample
        seq_num = self.bw_monitor.record_tx_sample(base_topic, len(payload_bytes))

        # Normalize egress key: if message was captured on a base (unnamespaced) topic
        # (e.g. /lidar_point_cloud from an unnamespaced sensor driver), resolve it to
        # the device-namespaced form (e.g. /ugv_01/lidar_point_cloud) so that remote
        # subscribers on RViz / ros2 topic echo using /ugv_01/... keys can match it.
        egress_topic = ros_topic
        is_transform_topic = ros_topic in ("/tf", "/tf_static") or ros_topic.endswith("/tf") or ros_topic.endswith("/tf_static")
        is_sys_topic = self.registry.is_system_topic(ros_topic) or ros_topic in ("/clock", "/rosout", "/parameter_events")
        if not is_transform_topic and not is_sys_topic and hasattr(self, 'my_dev_ns') and self.my_dev_ns:
            # Check if topic already carries device namespace prefix
            is_already_namespaced = (
                ros_topic.startswith(f"/{self.my_dev_ns}/") or
                ros_topic.startswith(f"/{self.my_dev_ns}")
            )
            if not is_already_namespaced:
                # Resolve to device-namespaced egress key
                clean_t = ros_topic if ros_topic.startswith("/") else "/" + ros_topic
                egress_topic = f"/{self.my_dev_ns}{clean_t}"

        # Perform Rule 2 Admission Control verification against live scheduler allowed set
        is_allowed = (ros_topic in self.scheduler.allowed_topics or base_topic in self.scheduler.allowed_topics or
                      egress_topic in self.scheduler.allowed_topics)
        prio = self.registry.get(base_topic)["priority"] if self.registry.exists(base_topic) else 5

        mesh_sample = MeshSample(
            key=egress_topic,
            payload=payload_bytes,
            allowed=is_allowed,
            priority=prio,
            sequence_number=seq_num,
            origin_ip=self.my_ip
        )

        if mesh_sample.allowed:
            is_hb = is_heartbeat_or_health_topic(ros_topic)
            is_cacheable_latched = any(k in ros_topic for k in ["robot_description", "tf_static", "map_metadata"]) or is_2d_occupancy_grid_topic(ros_topic) or is_rtabmap_3d_cloud_topic(ros_topic) or is_compressed_latched_topic(ros_topic)
            if is_cacheable_latched:
                payload_bytes = self._cache_latched_payload(egress_topic, payload_bytes, self.my_ip)
                mesh_sample.payload = payload_bytes
            is_demand_exempt = is_cacheable_latched or is_hb or any(k in ros_topic for k in ["tf", "clock", "rosout", "parameter_events"])
            if not is_demand_exempt and hasattr(self.forwarding, "has_subscribers") and not self.forwarding.has_subscribers(egress_topic):
                now_log = time.monotonic()
                demand_log = getattr(self, '_last_demand_log', None)
                if demand_log is None:
                    demand_log = {}
                    self._last_demand_log = demand_log
                if now_log - demand_log.get(mesh_sample.key, 0.0) >= 5.0:
                    demand_log[mesh_sample.key] = now_log
                    print(f"[DEMAND] {mesh_sample.key} (0 Remote Subscribers — Egress Skipped)")
            else:
                print(f"[ALLOW] {mesh_sample.key} (Seq #{seq_num}, Size: {len(payload_bytes)} B)")
                self.forwarding.forward(mesh_sample)
        else:
            print(f"[BLOCK ] {mesh_sample.key}")

    #####################################################################

    def update_scheduler(self, current_loss_percent=None):

        # Record local node heartbeat activity and publish 1 Hz local status topics
        DATA_PROVIDER.record_node_activity(self.my_ip)
        try:
            active_net, ap_stat = DATA_PROVIDER.get_local_link_and_ap_status(self.my_ip)
            if getattr(self, "ros_bridge", None):
                self.ros_bridge.publish_device_status(active_net, ap_stat)
        except Exception:
            pass

        #
        # Update registry with live measured bandwidths, Tx/Rx rates, and data sizes
        #

        self.registry.update_measured_metrics(
            self.bw_monitor.get_all_metrics()
        )

        self.scheduler.available_bandwidth = self.max_bandwidth

        self.scheduler.schedule()

        #
        # Apply congestion controller feedback (local + peer receiver feedback loss)
        #

        effective_loss = current_loss_percent if current_loss_percent is not None else self.bw_monitor.get_max_loss_percent()

        self.congestion.update_feedback(
            effective_loss,
            self.scheduler,
            self.registry
        )

        #
        # Log Priority Scheduler & Real-Time Topic Admission snapshot to log files
        #

        self.scheduler_logger.log_snapshot(self.registry, self.scheduler, self.congestion)

        #
        # Broadcast Peer Table & Best 2 Neighbor Selection state over Zenoh Control Plane
        #
        try:
            peer_nodes = DATA_PROVIDER.get_nodes()
            peer_table_payload = json.dumps({
                "timestamp": time.time(),
                "sender_ip": self.my_ip,
                "nodes": peer_nodes
            }).encode("utf-8")
            self.forward_session.put(f"filtered/_mesh_peer_table/{self.my_ip}", peer_table_payload)
        except Exception:
            pass

    #####################################################################

    def run(self):

        try:
            while self.running:
                self.update_scheduler()
                time.sleep(1)

        except KeyboardInterrupt:
            self.shutdown()

    #####################################################################

    def shutdown(self):

        print()
        print("Stopping Mesh Control Plane")
        print()

        self.running = False
        DATA_PROVIDER.set_mesh_node_running(False)
        self.forwarding.statistics()
        self.receiver.stop()
        self.peer.close()
        self.forward_session.close()


########################################################################

if __name__ == "__main__":

    node = MeshNode()
    node.run()
