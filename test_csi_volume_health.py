"""Unit tests for the offline CSI volume health validator."""

import unittest

from csi_volume_health import (
    AttachmentEvent,
    CONDITION_ABNORMAL,
    CONDITION_NORMAL,
    MountEvent,
    NodeEvent,
    NodeStageEvent,
    PodRecord,
    VolumeConditionEvent,
    VolumeHealthValidator,
)


def healthy_volume(validator, volume="vol-1", node="node-a", ts=1.0):
    """Register a fully attached, staged and mounted healthy volume."""
    validator.add_attachment(AttachmentEvent(volume, node, True, ts))
    validator.add_stage(NodeStageEvent(volume, node, True, ts))
    validator.add_mount(MountEvent(volume, node, True, ts))
    validator.add_condition(VolumeConditionEvent(
        volume, CONDITION_NORMAL, ts))


class AvailableVolumeTest(unittest.TestCase):
    def test_healthy_volume_is_available(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        report = v.validate()
        self.assertEqual(report.slices[-1].available_volumes, ["vol-1"])
        self.assertEqual(report.slices[-1].unavailable_volumes, [])

    def test_abnormal_condition_makes_volume_unavailable(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_ABNORMAL, 2.0, message="io error"))
        report = v.validate()
        self.assertEqual(report.slices[-1].available_volumes, [])
        self.assertEqual(report.slices[-1].unavailable_volumes, ["vol-1"])

    def test_detached_volume_is_unavailable(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_attachment(AttachmentEvent("vol-1", "node-a", False, 2.0))
        report = v.validate()
        self.assertEqual(report.slices[-1].available_volumes, [])


class OutOfOrderConditionTest(unittest.TestCase):
    def test_out_of_order_conditions_are_reordered(self):
        # Abnormal@t=3 delivered before Normal@t=2: after reordering the
        # final state is Abnormal, and t=2 must show a healthy volume.
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_ABNORMAL, 3.0))
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_NORMAL, 2.0))
        report = v.validate()
        by_ts = {s.timestamp: s for s in report.slices}
        self.assertEqual(by_ts[2.0].available_volumes, ["vol-1"])
        self.assertEqual(by_ts[3.0].unavailable_volumes, ["vol-1"])

    def test_recovery_after_abnormal(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_ABNORMAL, 2.0))
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_NORMAL, 4.0, message="recovered"))
        report = v.validate()
        by_ts = {s.timestamp: s for s in report.slices}
        self.assertEqual(by_ts[2.0].unavailable_volumes, ["vol-1"])
        self.assertEqual(by_ts[4.0].available_volumes, ["vol-1"])
        recoveries = [r for r in report.recovery_order
                      if r["kind"] == "volume-recovered"]
        self.assertEqual(len(recoveries), 1)
        self.assertEqual(recoveries[0]["volume_handle"], "vol-1")
        self.assertEqual(recoveries[0]["timestamp"], 4.0)


class NodeDisconnectTest(unittest.TestCase):
    def test_disconnect_makes_volume_and_pod_unavailable(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_pod(PodRecord("web", "default", "node-a", ["vol-1"], 1.5))
        v.add_node_event(NodeEvent("node-a", False, 2.0))
        report = v.validate()
        last = report.slices[-1]
        self.assertEqual(last.available_volumes, [])
        self.assertEqual(last.affected_pods, ["default/web"])

    def test_reconnect_recovers_volume_and_pod(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_pod(PodRecord("web", "default", "node-a", ["vol-1"], 1.5))
        v.add_node_event(NodeEvent("node-a", False, 2.0))
        v.add_node_event(NodeEvent("node-a", True, 5.0))
        report = v.validate()
        last = report.slices[-1]
        self.assertEqual(last.available_volumes, ["vol-1"])
        self.assertEqual(last.affected_pods, [])
        kinds = [r["kind"] for r in report.recovery_order]
        self.assertIn("node-reconnected", kinds)
        self.assertIn("volume-recovered", kinds)
        self.assertIn("pod-recovered", kinds)

    def test_scheduling_on_disconnected_node_is_erroneous(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_node_event(NodeEvent("node-a", False, 2.0))
        v.add_pod(PodRecord("late", "default", "node-a", ["vol-1"], 3.0))
        report = v.validate()
        self.assertEqual(len(report.erroneous_scheduling), 1)
        entry = report.erroneous_scheduling[0]
        self.assertEqual(entry["pod"], "default/late")
        self.assertIn("node-disconnected", entry["reasons"])


class ErroneousSchedulingTest(unittest.TestCase):
    def test_pod_scheduled_on_abnormal_volume(self):
        # The reported scenario: VolumeCondition is Abnormal but a pod is
        # still scheduled against the volume based on a stale condition.
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_ABNORMAL, 2.0))
        v.add_pod(PodRecord("bad", "default", "node-a", ["vol-1"], 3.0))
        report = v.validate()
        self.assertEqual(len(report.erroneous_scheduling), 1)
        entry = report.erroneous_scheduling[0]
        self.assertEqual(entry["timestamp"], 3.0)
        self.assertIn("volume-unavailable:vol-1", entry["reasons"])
        # And the pod stays affected in the final slice.
        self.assertEqual(report.slices[-1].affected_pods, ["default/bad"])

    def test_pod_scheduled_before_failure_is_not_erroneous(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_pod(PodRecord("ok", "default", "node-a", ["vol-1"], 1.5))
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_ABNORMAL, 2.0))
        report = v.validate()
        self.assertEqual(report.erroneous_scheduling, [])
        self.assertEqual(report.slices[-1].affected_pods, ["default/ok"])


class ResidualMountTest(unittest.TestCase):
    def test_mounted_after_detach_is_residual(self):
        # NodeStage/mount state still says mounted although the
        # VolumeAttachment is gone.
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_attachment(AttachmentEvent("vol-1", "node-a", False, 2.0))
        report = v.validate()
        kinds = {m["kind"] for m in report.residual_mounts}
        self.assertIn("residual-mount", kinds)
        self.assertIn("stale-node-stage", kinds)
        mount = next(m for m in report.residual_mounts
                     if m["kind"] == "residual-mount")
        self.assertEqual(mount["first_detected"], 2.0)
        self.assertIn("attachment-detached", mount["reasons"])

    def test_mount_on_disconnected_node_is_residual(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_node_event(NodeEvent("node-a", False, 2.0))
        report = v.validate()
        residual = [m for m in report.residual_mounts
                    if m["kind"] == "residual-mount"]
        self.assertEqual(len(residual), 1)
        self.assertIn("node-disconnected", residual[0]["reasons"])

    def test_unmount_clears_residual(self):
        v = VolumeHealthValidator()
        healthy_volume(v)
        v.add_attachment(AttachmentEvent("vol-1", "node-a", False, 2.0))
        v.add_mount(MountEvent("vol-1", "node-a", False, 3.0))
        v.add_stage(NodeStageEvent("vol-1", "node-a", False, 3.0))
        report = v.validate()
        self.assertEqual(report.slices[-1].residual_mounts, [])


class RecoveryOrderTest(unittest.TestCase):
    def test_recovery_order_across_volumes_and_pods(self):
        v = VolumeHealthValidator()
        healthy_volume(v, volume="vol-1", node="node-a", ts=1.0)
        healthy_volume(v, volume="vol-2", node="node-b", ts=1.0)
        v.add_pod(PodRecord("p1", "default", "node-a", ["vol-1"], 1.5))
        v.add_pod(PodRecord("p2", "default", "node-b", ["vol-2"], 1.5))
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_ABNORMAL, 2.0))
        v.add_condition(VolumeConditionEvent(
            "vol-2", CONDITION_ABNORMAL, 3.0))
        # vol-2 recovers before vol-1.
        v.add_condition(VolumeConditionEvent(
            "vol-2", CONDITION_NORMAL, 4.0))
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_NORMAL, 5.0))
        report = v.validate()
        sequence = [(r["kind"], r.get("volume_handle") or r.get("pod"))
                    for r in report.recovery_order]
        self.assertEqual(sequence, [
            ("volume-recovered", "vol-2"),
            ("pod-recovered", "default/p2"),
            ("volume-recovered", "vol-1"),
            ("pod-recovered", "default/p1"),
        ])

    def test_pod_recovers_only_after_all_its_volumes_recover(self):
        v = VolumeHealthValidator()
        healthy_volume(v, volume="vol-1", node="node-a", ts=1.0)
        healthy_volume(v, volume="vol-2", node="node-a", ts=1.0)
        v.add_pod(PodRecord("multi", "default", "node-a",
                            ["vol-1", "vol-2"], 1.5))
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_ABNORMAL, 2.0))
        v.add_condition(VolumeConditionEvent(
            "vol-2", CONDITION_ABNORMAL, 2.0))
        v.add_condition(VolumeConditionEvent(
            "vol-1", CONDITION_NORMAL, 3.0))
        # vol-2 still abnormal: pod must remain affected at t=3.
        v.add_condition(VolumeConditionEvent(
            "vol-2", CONDITION_NORMAL, 4.0))
        report = v.validate()
        by_ts = {s.timestamp: s for s in report.slices}
        self.assertEqual(by_ts[3.0].affected_pods, ["default/multi"])
        self.assertEqual(by_ts[4.0].affected_pods, [])
        pod_recoveries = [r for r in report.recovery_order
                          if r["kind"] == "pod-recovered"]
        self.assertEqual(len(pod_recoveries), 1)
        self.assertEqual(pod_recoveries[0]["timestamp"], 4.0)


if __name__ == "__main__":
    unittest.main()
