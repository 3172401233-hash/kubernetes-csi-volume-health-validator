"""Offline CSI volume health validator.

This module performs a purely local, time-sliced analysis of exported
Kubernetes / CSI state. It never connects to a Kubernetes API server;
all inputs (VolumeCondition, VolumeAttachment, NodeStage, Pod, mount
status and node events) are supplied as plain Python objects or JSON.

The validator answers, per time slice:
  * which volumes are available,
  * which pods are affected,
and globally:
  * erroneous scheduling decisions (pod scheduled onto an unhealthy
    volume or a disconnected node),
  * residual mounts / stale NodeStage state,
  * the order in which volumes, nodes and pods recovered.

Compatible with Python 3.8.2 (no 3.9+ syntax).
"""

import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

CONDITION_NORMAL = "Normal"
CONDITION_ABNORMAL = "Abnormal"

# Event kinds, in the order they must be applied within one timestamp.
_KIND_NODE = 0
_KIND_ATTACHMENT = 1
_KIND_CONDITION = 2
_KIND_STAGE = 3
_KIND_MOUNT = 4
_KIND_POD = 5


# ---------------------------------------------------------------------------
# Input records
# ---------------------------------------------------------------------------

@dataclass
class VolumeConditionEvent:
    """A CSI VolumeCondition observation (Normal/Abnormal)."""
    volume_handle: str
    condition: str
    timestamp: float
    message: str = ""


@dataclass
class AttachmentEvent:
    """A VolumeAttachment transition (attached/detached) for a volume/node."""
    volume_handle: str
    node: str
    attached: bool
    timestamp: float


@dataclass
class NodeStageEvent:
    """A NodeStageVolume / NodeUnstageVolume observation."""
    volume_handle: str
    node: str
    staged: bool
    timestamp: float


@dataclass
class MountEvent:
    """Observed mount status of a volume on a node."""
    volume_handle: str
    node: str
    mounted: bool
    timestamp: float


@dataclass
class NodeEvent:
    """Node connectivity transition; connected=False means the node is
    unreachable (network partition, kubelet down, ...)."""
    node: str
    connected: bool
    timestamp: float


@dataclass
class PodRecord:
    """A pod scheduling decision plus the volumes it consumes."""
    name: str
    namespace: str
    node: str
    volume_handles: List[str]
    scheduled_at: float

    @property
    def qualified_name(self) -> str:
        return "%s/%s" % (self.namespace, self.name)


# ---------------------------------------------------------------------------
# Report records
# ---------------------------------------------------------------------------

@dataclass
class TimeSlice:
    timestamp: float
    available_volumes: List[str] = field(default_factory=list)
    unavailable_volumes: List[str] = field(default_factory=list)
    affected_pods: List[str] = field(default_factory=list)
    residual_mounts: List[Dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "timestamp": self.timestamp,
            "available_volumes": list(self.available_volumes),
            "unavailable_volumes": list(self.unavailable_volumes),
            "affected_pods": list(self.affected_pods),
            "residual_mounts": [dict(m) for m in self.residual_mounts],
        }


@dataclass
class HealthReport:
    slices: List[TimeSlice] = field(default_factory=list)
    erroneous_scheduling: List[Dict] = field(default_factory=list)
    residual_mounts: List[Dict] = field(default_factory=list)
    recovery_order: List[Dict] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "slices": [s.to_dict() for s in self.slices],
            "erroneous_scheduling": [dict(e) for e in self.erroneous_scheduling],
            "residual_mounts": [dict(m) for m in self.residual_mounts],
            "recovery_order": [dict(r) for r in self.recovery_order],
        }


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------

class VolumeHealthValidator:
    """Replays exported cluster state and validates volume health.

    Inputs may be appended in any order; events are re-sorted by
    (timestamp, kind, insertion order) so out-of-order VolumeCondition
    deliveries are handled deterministically.
    """

    def __init__(self) -> None:
        self.conditions: List[VolumeConditionEvent] = []
        self.attachments: List[AttachmentEvent] = []
        self.stages: List[NodeStageEvent] = []
        self.mounts: List[MountEvent] = []
        self.node_events: List[NodeEvent] = []
        self.pods: List[PodRecord] = []

    # -- input registration -------------------------------------------------

    def add_condition(self, event: VolumeConditionEvent) -> None:
        self.conditions.append(event)

    def add_attachment(self, event: AttachmentEvent) -> None:
        self.attachments.append(event)

    def add_stage(self, event: NodeStageEvent) -> None:
        self.stages.append(event)

    def add_mount(self, event: MountEvent) -> None:
        self.mounts.append(event)

    def add_node_event(self, event: NodeEvent) -> None:
        self.node_events.append(event)

    def add_pod(self, pod: PodRecord) -> None:
        self.pods.append(pod)

    # -- analysis -----------------------------------------------------------

    def _timeline(self) -> List[Tuple[float, int, int, str, object]]:
        """Flatten all inputs into a sortable event timeline."""
        events = []  # (timestamp, kind-priority, seq, kind-name, payload)
        seq = 0

        def push(ts, kind, name, payload):
            nonlocal seq
            events.append((ts, kind, seq, name, payload))
            seq += 1

        for e in self.node_events:
            push(e.timestamp, _KIND_NODE, "node", e)
        for e in self.attachments:
            push(e.timestamp, _KIND_ATTACHMENT, "attachment", e)
        for e in self.conditions:
            push(e.timestamp, _KIND_CONDITION, "condition", e)
        for e in self.stages:
            push(e.timestamp, _KIND_STAGE, "stage", e)
        for e in self.mounts:
            push(e.timestamp, _KIND_MOUNT, "mount", e)
        for p in self.pods:
            push(p.scheduled_at, _KIND_POD, "pod", p)

        # Sorting by (timestamp, kind, seq) repairs out-of-order delivery
        # and makes same-timestamp application deterministic.
        events.sort(key=lambda item: (item[0], item[1], item[2]))
        return events

    def validate(self) -> HealthReport:
        condition: Dict[str, str] = {}
        attached: Dict[str, Dict[str, bool]] = {}
        staged: Dict[Tuple[str, str], bool] = {}
        mounted: Dict[Tuple[str, str], bool] = {}
        node_connected: Dict[str, bool] = {}
        known_volumes = set()
        scheduled_pods: List[PodRecord] = []

        report = HealthReport()
        volume_available: Dict[str, bool] = {}
        pod_affected: Dict[str, bool] = {}
        residual_seen: Dict[Tuple[str, str, str], Dict] = {}

        def is_node_connected(node: str) -> bool:
            return node_connected.get(node, True)

        def volume_is_available(volume: str) -> bool:
            if condition.get(volume, CONDITION_NORMAL) == CONDITION_ABNORMAL:
                return False
            for node, is_attached in attached.get(volume, {}).items():
                if is_attached and is_node_connected(node):
                    return True
            return False

        def pod_is_affected(pod: PodRecord) -> bool:
            if not is_node_connected(pod.node):
                return True
            return any(not volume_is_available(v) for v in pod.volume_handles)

        def current_residual_mounts() -> List[Dict[str, str]]:
            findings = []
            for (volume, node), is_mounted in sorted(mounted.items()):
                if not is_mounted:
                    continue
                reasons = []
                if not attached.get(volume, {}).get(node, False):
                    reasons.append("attachment-detached")
                if not is_node_connected(node):
                    reasons.append("node-disconnected")
                if condition.get(volume, CONDITION_NORMAL) == CONDITION_ABNORMAL:
                    reasons.append("volume-abnormal")
                if reasons:
                    findings.append({
                        "kind": "residual-mount",
                        "volume_handle": volume,
                        "node": node,
                        "reasons": list(reasons),
                    })
            for (volume, node), is_staged in sorted(staged.items()):
                if is_staged and not attached.get(volume, {}).get(node, False):
                    findings.append({
                        "kind": "stale-node-stage",
                        "volume_handle": volume,
                        "node": node,
                        "reasons": ["attachment-detached"],
                    })
            return findings

        def record_recoveries(timestamp: float) -> None:
            for volume in sorted(known_volumes):
                available = volume_is_available(volume)
                previous = volume_available.get(volume)
                if previous is False and available:
                    report.recovery_order.append({
                        "kind": "volume-recovered",
                        "volume_handle": volume,
                        "timestamp": timestamp,
                    })
                volume_available[volume] = available
            for pod in scheduled_pods:
                affected = pod_is_affected(pod)
                name = pod.qualified_name
                previous = pod_affected.get(name)
                if previous is True and not affected:
                    report.recovery_order.append({
                        "kind": "pod-recovered",
                        "pod": name,
                        "timestamp": timestamp,
                    })
                pod_affected[name] = affected

        events = self._timeline()
        index = 0
        while index < len(events):
            timestamp = events[index][0]
            # Apply every event belonging to this time slice.
            while index < len(events) and events[index][0] == timestamp:
                _, _, _, kind, payload = events[index]
                index += 1
                if kind == "node":
                    node_connected[payload.node] = payload.connected
                    if payload.connected:
                        report.recovery_order.append({
                            "kind": "node-reconnected",
                            "node": payload.node,
                            "timestamp": timestamp,
                        })
                elif kind == "attachment":
                    known_volumes.add(payload.volume_handle)
                    attached.setdefault(payload.volume_handle, {})[
                        payload.node] = payload.attached
                elif kind == "condition":
                    known_volumes.add(payload.volume_handle)
                    condition[payload.volume_handle] = payload.condition
                elif kind == "stage":
                    known_volumes.add(payload.volume_handle)
                    staged[(payload.volume_handle, payload.node)] = payload.staged
                elif kind == "mount":
                    known_volumes.add(payload.volume_handle)
                    mounted[(payload.volume_handle, payload.node)] = payload.mounted
                elif kind == "pod":
                    scheduled_pods.append(payload)
                    reasons = []
                    if not is_node_connected(payload.node):
                        reasons.append("node-disconnected")
                    for volume in payload.volume_handles:
                        if not volume_is_available(volume):
                            reasons.append("volume-unavailable:%s" % volume)
                    if reasons:
                        report.erroneous_scheduling.append({
                            "pod": payload.qualified_name,
                            "node": payload.node,
                            "timestamp": timestamp,
                            "reasons": reasons,
                        })

            record_recoveries(timestamp)

            residuals = current_residual_mounts()
            for finding in residuals:
                key = (finding["kind"], finding["volume_handle"], finding["node"])
                if key not in residual_seen:
                    entry = dict(finding)
                    entry["first_detected"] = timestamp
                    residual_seen[key] = entry
                    report.residual_mounts.append(entry)

            available = sorted(v for v in known_volumes
                               if volume_is_available(v))
            unavailable = sorted(v for v in known_volumes
                                 if not volume_is_available(v))
            affected = sorted(p.qualified_name for p in scheduled_pods
                              if pod_is_affected(p))
            report.slices.append(TimeSlice(
                timestamp=timestamp,
                available_volumes=available,
                unavailable_volumes=unavailable,
                affected_pods=affected,
                residual_mounts=residuals,
            ))

        report.recovery_order.sort(key=lambda r: r["timestamp"])
        return report


# ---------------------------------------------------------------------------
# JSON scenario loading / CLI
# ---------------------------------------------------------------------------

def load_scenario(path: str) -> VolumeHealthValidator:
    """Build a validator from a JSON scenario file (see examples/)."""
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    validator = VolumeHealthValidator()
    for item in data.get("conditions", []):
        validator.add_condition(VolumeConditionEvent(
            volume_handle=item["volume_handle"],
            condition=item["condition"],
            timestamp=item["timestamp"],
            message=item.get("message", ""),
        ))
    for item in data.get("attachments", []):
        validator.add_attachment(AttachmentEvent(
            volume_handle=item["volume_handle"],
            node=item["node"],
            attached=item["attached"],
            timestamp=item["timestamp"],
        ))
    for item in data.get("node_stages", []):
        validator.add_stage(NodeStageEvent(
            volume_handle=item["volume_handle"],
            node=item["node"],
            staged=item["staged"],
            timestamp=item["timestamp"],
        ))
    for item in data.get("mounts", []):
        validator.add_mount(MountEvent(
            volume_handle=item["volume_handle"],
            node=item["node"],
            mounted=item["mounted"],
            timestamp=item["timestamp"],
        ))
    for item in data.get("node_events", []):
        validator.add_node_event(NodeEvent(
            node=item["node"],
            connected=item["connected"],
            timestamp=item["timestamp"],
        ))
    for item in data.get("pods", []):
        validator.add_pod(PodRecord(
            name=item["name"],
            namespace=item.get("namespace", "default"),
            node=item["node"],
            volume_handles=list(item.get("volume_handles", [])),
            scheduled_at=item["scheduled_at"],
        ))
    return validator


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Offline CSI volume health validator "
                    "(does not connect to Kubernetes).")
    parser.add_argument("scenario", help="Path to a JSON scenario file.")
    args = parser.parse_args(argv)

    report = load_scenario(args.scenario).validate()
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
