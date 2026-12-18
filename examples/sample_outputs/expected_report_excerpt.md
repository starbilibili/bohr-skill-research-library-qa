ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY

> 本文件为合成示例节选，仅展示 qa_report.md 的排版与字段形状，不代表任何真实案例或官方测试集输出。

# 科研知识库问答 · synthetic-optics（节选）

## 3 逐问结论与行动边界

### Q1 现行阈值和校准表读数分别是多少？
answered_grounded · L1_actionable
- can_proceed · 可用现行阈值核对 A 读数。
- needs_confirmation ·
- scope_limitations ·
- missing_or_blocked_materials · []

### Q4 是否有独立复现实验的误差分布？
insufficient_evidence · L3_blocked_insufficient
- can_proceed ·
- needs_confirmation ·
- scope_limitations ·
- missing_or_blocked_materials · ['独立复现实验的逐次观测及误差表']

## 5 证据缺口与冲突

### 5.1 阻塞问题
- 无

### 5.2 版本与元数据冲突
- 无

### 5.3 逐问行动边界

| 问题 | 等级 | 可推进 | 需确认 | 范围限制 | 缺件/受阻 |
|---|---|---|---|---|---|
| Q1 | L1_actionable | 可用现行阈值核对 A 读数。 | — | — | — |
| Q2 | L2_needs_confirmation | — | 仅供追溯，执行前核对 v2。 | — | — |
| Q3 | L2_needs_confirmation | — | 因果解释需原始温度曲线。 | — | — |
| Q4 | L3_blocked_insufficient | — | — | — | 独立复现实验的逐次观测及误差表 |

### 5.4 非阻塞告警与范围
- 无
- 范围 · local indexed evidence only

## 6 重放与恢复
按 tool_trace.json 中 replay_cmd 的顺序在同一输入快照上重放，按 SHA-256 核对文件。
