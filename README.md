# kubernetes-csi-volume-health-validator

离线验证 CSI 卷健康、挂载和故障状态的时间切片分析器。

## 背景

当 CSI `VolumeCondition` 报告 `Abnormal`，但节点上的 NodeStage/挂载状态仍显示
`mounted` 时，调度器可能基于过期的 condition 把新 Pod 继续调度到故障卷上。本工具
把导出的集群状态按时间切片回放，找出这类不一致。

## 重要说明：不连接 Kubernetes

本工具**完全不连接 Kubernetes API Server**，也不执行任何 CSI 调用。它只对
**已经导出**的静态数据（JSON 或 Python 对象）做纯本地计算，可安全地在任意
环境离线运行，用于事后分析、故障复盘和回归测试。

## 环境要求

- Python 3.8.2+（仅使用标准库，无第三方依赖）

## 输入

通过 `VolumeHealthValidator` 注册六类输入（可任意顺序、乱序追加）：

| 输入 | 类型 | 说明 |
| --- | --- | --- |
| VolumeCondition | `VolumeConditionEvent` | `Normal` / `Abnormal` 观测 |
| VolumeAttachment | `AttachmentEvent` | 卷与节点的 attach/detach |
| NodeStage | `NodeStageEvent` | NodeStage/Unstage 状态 |
| 挂载状态 | `MountEvent` | 节点上实际 mounted 状态 |
| 节点事件 | `NodeEvent` | 节点断连 / 重连 |
| Pod | `PodRecord` | 调度决策及其引用的卷 |

所有事件按 `(timestamp, 类型优先级, 插入顺序)` 重排，因此 **condition 乱序
到达**（例如 Abnormal 先于更早的 Normal 被录入）会被自动修正，同一时间戳内的
应用顺序也是确定性的。

## 输出

`validate()` 返回 `HealthReport`：

- `slices`：每个时间切片的 `available_volumes`、`unavailable_volumes`、
  `affected_pods`、`residual_mounts`。
- `erroneous_scheduling`：在卷不可用或节点断连时仍被调度的 Pod（错误调度）。
- `residual_mounts`：attachment 已分离 / 节点断连 / 卷 abnormal 但仍显示
  mounted 的**残留挂载**，以及 attachment 分离后仍未 unstage 的
  `stale-node-stage`，含首次检出时间。
- `recovery_order`：`node-reconnected`、`volume-recovered`、`pod-recovered`
  按时间排序的**恢复顺序**；Pod 只有在其全部卷恢复后才记为恢复。

判定规则：卷可用 = condition 非 Abnormal 且至少 attach 到一个已连接节点；
Pod 受影响 = 所在节点断连，或其任一引用卷不可用。

## 用法

命令行（读取 JSON 场景文件，输出完整报告）：

```bash
python3 csi_volume_health.py examples/scenario.json
```

作为库调用：

```python
from csi_volume_health import (
    VolumeHealthValidator, VolumeConditionEvent, AttachmentEvent,
    NodeStageEvent, MountEvent, NodeEvent, PodRecord,
)

v = VolumeHealthValidator()
v.add_attachment(AttachmentEvent("pvc-aaa", "node-1", True, 1.0))
v.add_stage(NodeStageEvent("pvc-aaa", "node-1", True, 1.0))
v.add_mount(MountEvent("pvc-aaa", "node-1", True, 1.0))
v.add_condition(VolumeConditionEvent("pvc-aaa", "Abnormal", 2.0))
v.add_pod(PodRecord("web-0", "default", "node-1", ["pvc-aaa"], 3.0))

report = v.validate()
print(report.erroneous_scheduling)  # web-0 在 abnormal 期间被调度
```

JSON 场景文件的格式见 `examples/scenario.json`（`conditions`、`attachments`、
`node_stages`、`mounts`、`node_events`、`pods` 六个数组）。

## 测试

```bash
python3 -m unittest test_csi_volume_health -v
```

覆盖：abnormal 状态、condition 乱序、节点断连/重连、错误调度、残留挂载、
卸载清理以及跨卷/跨 Pod 的恢复顺序。
