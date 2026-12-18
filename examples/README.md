# 光学漂移 · 合成演练

从包根运行 `python3 -B examples/run_minimal_demo.py`，或加入 `--stdlib-only --keep-out ../demo-run`（兼容 `--dest`）留存结果。
输入包含两份工单控制文件和八份归档文件。九份业务文本含任务说明，另有 case.json。
归档中有行政版表、书目、两个修订版、一份逐字节别名、实验记录、背景和校准表。
四问覆盖跨文件现行事实、历史对照、弱背景和未提供的复现实验。

minimal_case_replay.json 只模拟人工草稿，不能用于其他工单。
sample_outputs/expected_result_example.json 是带示例标记的局部展示，不参与执行或判定。
sample_outputs/expected_report_excerpt.md 与 expected_brief_excerpt.md 是报告与简报的可读化节选示例，同样不参与执行或判定。
演示从盘点到放行，另用工作区副本执行复制与真实回滚。对照输出的 summary、gates 和 fingerprint。
默认临时目录在退出时清理。留存目录中的 input、work、output、recovery_work 与 recovery 仅供本次复核。
