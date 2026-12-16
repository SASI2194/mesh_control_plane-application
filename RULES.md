# Mesh Control Plane — Mandatory Development Rules

> [!CAUTION]
> **PROTECTED FILE & SECURITY GOVERNANCE**:
> This document (`RULES.md`) contains the immutable engineering, architecture, network, and release rules for the Mesh Control Plane application. 
> **Modifying or updating this file requires password authentication via `python3 scripts/manage_rules.py unlock --password <pwd>`.** Unauthorized edits will trigger integrity verification alerts (`manage_rules.py verify`).

---

## RULE 1: Exclusive Control Plane Transport Policy & Inter-Device Zenoh Node Sharing
> **Data traveling from ROS 2 to Zenoh MUST travel ONLY through this Mesh Control Plane application.**
> 
> - **Direct Transport Prohibition**: Direct bypass of raw ROS 2 topics across physical network interfaces without passing through `mesh_node.py` is strictly forbidden.
> - **Filtered Key Mapping**: All inter-device topic traffic must be intercepted by `mesh_node.py`, sequence-tagged, scheduled according to priority (P1–P5), and forwarded exclusively over control plane keys (`filtered/**`).
> - **Access Control Enforcement**: Zenoh configuration (`zenoh_router_tcp.json5`) must enforce `"default_permission": "deny"` for un-admitted direct topic paths across physical interfaces.
> - **Strict Wireless Mesh Subnet Binding**: All inter-device control plane transport MUST strictly bind to the dedicated wireless mesh subnet (`192.168.3.0/24`, configured via `network.mesh_subnet_prefix` in `config/mesh.yaml`). Transport across secondary LAN/internet subnets (`192.168.12.x`) is strictly forbidden. If the wireless mesh interface is inactive, inter-device transmission MUST be held/discarded until the wireless link is established.
> - **Zenoh RMW & Device-Based Node Naming Integration**: ROS 2 execution uses `RMW_IMPLEMENTATION=rmw_zenoh_cpp` with `ROS_LOCALHOST_ONLY=0`. Each Mesh Control Plane Application node MUST declare an explicit, unique device-namespaced node name (e.g. `mesh_control_plane_receiver_ugv01`, `mesh_control_plane_transmitter_ugv01`) matching its assigned fleet device identity to enable inter-device Zenoh node discovery without node collision or FastDDS memory crash issues.

---

## RULE 2: Dynamic Priority Scheduling, Role Indication & End-to-End Differential Rate Governance
- **Publisher (Tx) vs. Subscriber (Rx) Role Indications**:
  Each system running `mesh_node.py` must explicitly indicate its active operational role(s) per topic:
  - **Publisher Role (Tx)**: Measures and displays the **Published Data Rate** (Tx Hz, Tx Msg Size, Tx Published Mbps) generated locally by ROS 2 before entering the transport.
  - **Subscriber Role (Rx)**: Measures and displays the **Subscribed Data Rate** (Rx Hz, Rx Msg Size, Rx Subscribed Mbps) that actually entered and traveled through the physical network interface (`filtered/**`).
- **End-to-End Throughput Differential Calculation**:
  The system must calculate and log the throughput difference and delivery efficiency between the publisher's generated rate and the subscriber's received rate:
  $$\Delta \text{Bandwidth} = \text{Tx Published Mbps} - \text{Rx Subscribed Mbps}$$
  $$\text{Delivery Ratio (\%)} = \left(\frac{\text{Rx Subscribed Mbps}}{\text{Tx Published Mbps}}\right) \times 100$$
  This differential determines exact end-to-end transport efficiency and verifies that admitted topics achieve 100% full delivery without packet loss across the mesh network.
- **Topic Priorities & Dynamic Scheduling**: Topics must be strictly assigned to priority tiers P1 (highest) through P5 (lowest) across `config/topics.yaml` (application sensor topics) and `config/system_topics.yaml` (ROS 2 system infrastructure topics: `/tf`, `/tf_static`, `/clock`, `/rosout`, `/parameter_events`). The `BandwidthScheduler` continuously evaluates dynamic bandwidth demand and admits topics from P1 downward until available network capacity (`maximum_bandwidth_mbps` in `config/mesh.yaml`) is satisfied.

---

## RULE 3: Configurable Packet Loss Tolerance, Tx/Rx Rate Cross-Verification & Dynamic Topic Shedding
- **Loss Tolerance Limit**: Maximum allowable packet loss limit is set to `5.0%` (`packet_loss_tolerance_percent` in `config/mesh.yaml`).
- **Transmitter (Tx) Rate Sharing & Receiver (Rx) Cross-Verification**: The receiver monitor must cross-verify received data rate (`Rx Hz`, `Rx Mbps`) against expected publisher transmission rate (`Tx Hz`, `Tx Mbps`). Throughput loss is calculated as:
  $$\text{Throughput Loss (\%)} = \max\left(\text{Sequence Gap Loss (\%)},\; \frac{\text{Tx Rate (Hz)} - \text{Rx Rate (Hz)}}{\text{Tx Rate (Hz)}} \times 100\%\right)$$
  A reduction in received Hz rate (e.g., 22.5 Hz received vs. 25.0 Hz transmitted) is cross-verified and flagged as active packet loss (10.0% loss).
- **Publisher (Tx) vs. Subscriber (Rx) Verification Display**:
  - **Publisher Role (Tx)**: Displays `TX LIVE 100%` or `ALLOWED` to reflect active data transmission without false receiver loss warnings on the publisher node.
  - **Subscriber Role (Rx)**: Displays `FULL DATA 100%` when Rx rate equals Tx rate, or `X% LOSS DETECTED` / `SHEDDED (X% LOSS)` when throughput is reduced.
- **Dynamic Shedding Mechanism**: If physical link quality degrades and cross-verified packet loss exceeds 5.0%, the `CongestionController` target-drops low-priority topics (P5, P4, P3, P2) one topic per step with a 20s shedding dwell timer to protect Priority 1 topics (`/topic_01` to `/topic_04`).
- **Decoupled Fast Hysteresis Recovery**: When packet loss settles below 3.0% (tolerance minus hysteresis), topics are rapidly re-admitted using a 5s fast recovery dwell timer.

---

## RULE 4: 9-Device Mesh Telemetry & Web Dashboard Standards
- **Supported Architecture**: Web portal must support all **9 mesh devices**:
  - **6 UGVs** (`UGV-01` to `UGV-06`): Jetson Orin compute + NetMetal AX radio.
  - **3 GCSs** (`GCS-01` to `GCS-03`): Processing System + Ethernet Switch + NetMetal AX radio.
- **Port & Access**: Web telemetry portal operates on HTTP port `8080` (`dashboard/server.py`) and must auto-start with `mesh_node.py`.

---

## RULE 5: Neighbour Selection Governance, Network Inclusivity & Dual-Active Bandwidth Sharing Policy
- **Dual-Active Neighbour Governance**: Every node maintains up to 2 active neighbours: **`ACTIVE_PRIMARY`** (Rank 1 / Best Quality Link) and **`ACTIVE_SECONDARY`** (Rank 2 / Secondary Active Link).
- **Dual-Active Bandwidth Sharing**: Available network bandwidth capacity is **dynamically shared (50%/50%)** across both active neighbours for multi-path data transport and load balancing.
- **Network Inclusivity Guarantee ("No Node Left Behind")**: If an edge device (e.g. `UGV-05`) has only 1 reachable peer connection (`UGV-01`), the connecting gateway node (`UGV-01`) **MUST allocate one of its 2 active neighbour slots (`ACTIVE_SECONDARY`) to `UGV-05`**, guaranteeing 100% network topology integration without isolating any active node.
- **Hot-Standby Backup Idle Peers**: Non-selected peers (Rank 3+) operate as **`DISCOVERED_IDLE`** (Hot Standby Backup) candidates and automatically step in if an active neighbour fails, goes offline, or drops signal below hard boundaries.
- **Lossless Payload Sequence Verification**: Every forwarded `MeshSample` payload must be packed with a 16-byte binary header (`!Qd`: 8-byte uint64 sequence number + 8-byte double timestamp). The receiver monitor (`scripts/mesh_verification.py`) must unpack sequence headers and track sequence gaps to verify 100% full data delivery (`[FULL DATA 100%]`).

---

## RULE 6: Non-Blocking Architecture & Low-Latency Performance
- **1ms Batching Limit**: Zenoh TCP transport configuration must enforce `batching.time_limit: 1` ms to prevent buffer delays over physical wireless links.
- **Thread Safety**: All state updates in memory must use thread synchronization (`threading.Lock`).

---

## RULE 7: Testing, Verification & Release Governance
- **Automated Testing**: Every code change must pass all automated test scripts in `test/` (`test_zenoh.py`, `test_realtime_bandwidth.py`, `test_congestion_controller.py`, `test_dashboard_server.py`, `test_manage_rules.py`).
- **Semantic Versioning**: All release tags must follow `vX.Y.Z` semantic versioning guidelines.
- **Manual Approval Directive**: Code must NEVER be pushed to GitHub (`git push`) automatically without explicit manual user approval following local verification.

---

## RULE 8: Demand-Driven Egress Governance & Interest-Based Network Transport
- **Interest-Based Zero-Egress Transport Policy**: Inter-device transport over physical mesh network interfaces (`enP5p1s0f0`) MUST operate strictly on a demand-driven basis for continuous streaming data topics.
- **Dynamic Subscriber Interest Verification**: `ForwardingEngine` must verify live remote subscriber matching (`pub.matching_status.matching == True`) before transmitting high-rate continuous topic payloads over Zenoh.
- **Zero Egress on Unrequested Streaming Topics**: When zero remote subscribers exist for a continuous streaming topic key (`filtered/55/<ns>/<topic>`), `mesh_node.py` MUST skip physical network transmission (`[DEMAND] <topic> (0 Remote Subscribers — Egress Skipped)`) and enforce **0.00 Mbps wireless egress**.
- **Latched Single-Publish Topic Governance Exemption**: Single-publish and latched state topics (`/robot_description`, `/tf_static`, `/map`, `/map_metadata`) are exempted from zero-egress demand suppression upon initial capture to ensure latched robot model definitions and static transform graphs are reliably distributed and cached across all active fleet devices upon system startup.
- **On-Demand Subscription Lifecycle**: Receiver nodes (`_demand_monitor_loop`) MUST NOT statically pre-subscribe to sensor data topics at startup. Remote subscriptions MUST be declared dynamically on-demand only when local external ROS 2 subscribers (e.g. RViz2) are detected, and MUST be undeclared immediately when external subscribers close.

---

## RULE 9: Mandatory Release History Synchronization & Documentation Policy
- **Itemized Release History**: Every software release tag (`vX.Y.Z`) MUST contain an itemized, line-by-line version control entry in `README.md` documenting all feature additions, parameter updates, architectural refactors, and bug fixes before git commits are finalized or tags are created.
- **Pre-Push Documentation Audit**: Git tags MUST NOT be pushed to remote repositories (`git push origin --tags`) without verified release history alignment in `README.md`.

---

## RULE 10: Mandatory Version Release Documentation & Deprecation Governance Policy
- **Mandatory README Update Per Version**: Every version update MUST update `README.md` with explicit release notes detailing configuration changes (e.g., `node_offline_timeout_seconds` updated to 60.0 seconds).
- **Explicit Version Deprecation Notice**: Non-recommended or experimental interim versions (such as `v5.2.0`, `v5.3.0`, and `v5.4.0`) MUST be explicitly marked as **NOT RECOMMENDED / DEPRECATED** in the `README.md` version control release table.

---

## RULE 11: Mandatory User Approval Directive for Network & Zenoh Configuration Files
- **Strict User Approval Requirement**: Modifying, editing, or re-configuring any Zenoh configuration file (`config/zenoh/zenoh_peer_tcp.json5`, `config/zenoh/zenoh_router_tcp.json5`, `.json`, `.json5`) or transport session definitions (`PEER_CONFIG`) is strictly prohibited without explicit prior user review and approval.
- **Unsanctioned Config Revert Policy**: If any network configuration file or `.json5` file is modified without explicit user authorization, the change MUST be immediately reverted back to its previous authorized state.

---

## RULE 12: Strict Monotonic Versioning Governance Policy
- **Semantic Version Format**: Version numbers MUST strictly follow `vX.Y.Z` semantic versioning format consisting of three integer numbers separated by dots (`.`), where:
  - **Major Version ($X$)**: Highest priority (breaking changes or architectural redesigns).
  - **Minor Version ($Y$)**: Medium priority (feature additions and enhancement releases).
  - **Patch Version ($Z$)**: Lowest priority (bug fixes and patch releases).
- **User Input Driven Versioning Policy**: Version tags and release version number increments MUST ONLY be assigned or incremented upon explicit user direction or input, aligned with the remote GitHub repository release baseline. AI agents MUST NOT auto-increment version tags on internal edits without user confirmation.
- **Strict Monotonic Progression**: Every new release version `vX2.Y2.Z2` MUST be strictly greater than any previously existing remote release version `vX1.Y1.Z1` ($X_2 > X_1$, or $X_2 = X_1 \land Y_2 > Y_1$, or $X_2 = X_1 \land Y_2 = Y_1 \land Z_2 > Z_1$).
- **Regression Prohibition**: Releasing, committing, or tagging a version lower than or equal to an existing higher remote release version is strictly FORBIDDEN and constitutes a version governance violation.
- **Mandatory Tag-Gated Commit Policy**: No release commit accompanied by a version tag SHALL be executed without an explicit version string provided by the user in the same instruction. Code changes may be committed without a tag as intermediate work-in-progress, but any commit representing a release MUST be gated on user-supplied version input. AI agents MUST NOT silently assign or reuse version tags across sessions.
- **Mandatory Rule 12 Cross-Verification Before Tag Application**: Before applying any user-provided version tag, the following three checks MUST be performed and their results explicitly reported to the user:
  1. **Format Check**: Version string matches `vX.Y.Z` with three non-negative integers — reject and report on failure.
  2. **Monotonic Check**: New version is strictly greater than the latest remote tag (verified via `git ls-remote --tags origin`) — reject and report on violation.
  3. **Source Check**: Version string originated from explicit user input in the current instruction — block if agent-initiated without user confirmation.
  All three checks MUST PASS before `git tag` and `git push` are executed.


---

## RULE 13: NetMetal AX Link-State Protection & Base Interval Override Governance
- **Condition A (Initial Hardware Telemetry Read on Startup)**: Upon initial launch of `mesh_node.py` or dashboard services, the system MUST directly query the local NetMetal AX radio parameters (`/interface/wifi/registration-table` or interface print). If NetMetal AX reports an active physical connection or registered peers, mode switching MUST be suppressed immediately.
- **Condition B (Connected State Switchover Prohibition & Traffic Protection)**: If the device is actively connected to the network (confirmed by active NetMetal AX physical port throughput on `/proc/net/dev` $\ge 20.0\text{ kB/s}$, NetMetal AX wireless registrations $> 0$, or active application heartbeats), radio mode switching and search probe toggling are **STRICTLY PROHIBITED** across ALL devices. Probe countdown timers MUST be immediately paused and reset to `0.0`.
- **Condition C (Dwell Timer Hold, 15-Second Disconnection Guard & Station-Bridge-First Probe)**: Any running probe countdown timer MUST be immediately held and reset to `0.0` upon detection of active link or network traffic. The probe timer can ONLY begin counting down if the device status explicitly confirms zero NetMetal port traffic ($< 20.0\text{ kB/s}$), zero wireless links, and zero peer heartbeats for more than 15 consecutive seconds. Once triggered, disconnected nodes MUST start their rank-staggered `switching_interval_seconds` dwell in `STATION-BRIDGE` first to listen for an active AP before toggling to `AP` and alternating on `switching_interval_seconds`.
- **Condition D (Anti-Oscillation Hysteresis Lock)**: When switching from `STATION-BRIDGE` to `MASTER-AP` (or vice versa), if a connection was established within the last 60 seconds, a secondary switchover is blocked for at least 120 seconds to prevent rapid ping-pong oscillation between Access Point and Station modes.
- **Condition E (Higher-Hierarchy Heartbeat-Gated Role Transition)**: Any device connected to the network SHALL NOT toggle or switch roles without an authenticated heartbeat signal received from a higher-hierarchy device over the network. When a disconnected higher-hierarchy device (including Rank 1 / GCS-01) powers on, it probes and connects to the existing network as a `STATION-BRIDGE` client; ONLY AFTER bidirectional Zenoh heartbeats are established over the network may higher-hierarchy promotion and lower-hierarchy demotion occur.

---

## RULE 14: NetMetal AX Interface-Scoped Traffic Measurement Governance
- **Configured NetMetal Port Resolution**: Link-state traffic monitoring (`_get_physical_interface_traffic_rate()` / `is_actively_connected_to_network()` in `dashboard/server.py`) MUST measure `/proc/net/dev` bytes **strictly** on the local physical interface(s) reaching the device's configured NetMetal AX `radio_ip` (`config/routeros.yaml` / `config/failover.yaml`), resolved dynamically via kernel route lookup (`ip route get <radio_ip>`) and local mesh subnet interface binding (`_get_netmetal_interfaces()`).
- **Non-Mesh Interface Exclusion**: Unrelated host network interfaces (such as management Wi-Fi `wlp2s0`, loopback `lo`, or virtual bridges) MUST be excluded so non-mesh traffic never suppresses wireless failover probing.
- **Zero-Interface & Sub-Interval Protection**: If no NetMetal-connected physical interface is resolved, reported traffic rate MUST be `0.0 kB/s`. Consecutive checks spaced less than `0.5s` apart MUST return the last computed rate rather than dividing small packet bursts by sub-millisecond deltas.



