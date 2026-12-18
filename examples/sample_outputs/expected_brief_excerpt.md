ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY

> 本文件为合成示例节选，仅展示 final_reply_brief.md 的科研执行摘要形状，不代表任何真实案例或官方测试集输出。

**complete**

# synthetic-optics · 科研执行摘要
8 项资料，6 条引句，4/4 题已核。

## Q1 · answered_grounded · L1_actionable
- S1 现行漂移阈值为 8 单位。
- S2 校准表中 A 的读数为 7 单位。
- 可推进：可用现行阈值核对 A 读数。

## Q2 · answered_grounded · L2_needs_confirmation
- S3 旧版允许跳过校准。
- S4 现行版禁止跳过校准。
- 需确认：仅供追溯，执行前核对 v2。

## Q3 · partially_answered · L2_needs_confirmation
- S5 记录把校准后的漂移描述为 stable。
- S6 热稳定过程可能影响漂移，仅作背景。
- 需确认：因果解释需原始温度曲线。

## Q4 · insufficient_evidence · L3_blocked_insufficient
- S7 当前可检索材料未提供独立复现实验的误差分布。
- 缺件：独立复现实验的逐次观测及误差表

复核：qa_report.md · evidence_citations.csv · library_manifest.csv · tool_trace.json

---

降级形态示例（Gate 6 失败时）：首行改为 **partial**，正文保留逐问结论，
末尾追加阻塞原因；result.json 同步降为 partial 且保留全部已核验答案与引句。
