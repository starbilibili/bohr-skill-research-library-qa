## 好任务

痛点量化：接手跨版本科研档案库时，旧规程、新规程、修订勘误、重复附件与参考文献常混杂于同一目录。
合成反例中，旧版阈值 `12 units` 且允许跳过校准，现行版 `8 units` 且禁止跳过；
若误将旧版或参考区数字回链为现行事实，下游实验或决策会直接沿用已撤回结论。
本 Skill 将可信交接粒度缩小到每条独立陈述（`S1..Sn`）：每句必链原件、`version_status`、四级坐标与逐字引句，并对缺证、冲突、权限与扫描边界分级拒答。
即使目录不可枚举或部分文件损坏，交接方仍能看到已查范围、阻塞清单与可复跑恢复路径。

## 好作品

60 秒开箱（包根运行，产物保留可查）：

```sh
python3 -B examples/run_minimal_demo.py --keep-out /tmp/s7-demo
```

首屏 JSON 输出含 `kept_dir`、`artifacts.result.json`、`artifacts.qa_report.md`、`summary.files=8`、`gates=8`、`rollback="verified"`。
纯标准库加 `--stdlib-only`；Python 3.9+ 标准库可独立运行，外部 PDF 工具按可用性降级。
正式工单通过单入口 `skill_runner.py run-auto` 一键完成盘点、谱系、检索、自动接地初稿、编译与 8/8 门禁（`<= 5` 步无非零报错）。

1. **零摩擦盘点与多格式规范化**：不跟随软链完成 6 维盘点，向上探测父级 `case.json` 与嵌套 `materials_dir` 并隔离控制文件。
2. **异构学术解析**：规范抽取 PubMed/JATS XML（区分 `ArticleTitle` 与刊名、剥离作者机构）、LaTeX `.tex`、HTML `<meta>`、NBIB/RIS、CSL-JSON 与 PDF 多后端降级文本。
3. **谱系归并与差异审计**：SHA-256 副本共用代表件且保留全路径；行政表、版头与 DOI/arXiv/PMID/PMCID/ISSN/ISBN 共同支撑谱系；段落对比突出数值与否定变化，默认隔离旧版与参考/书目库。
4. **独立陈述核验与防线**：每条陈述一句一义、多引文不连坐、含非现行引文禁标 `L1_actionable`；`verify_prose_numbers` 防止散文数字幻觉，缺证诚实输出 `unknown` 并列明缺件。
5. **保真预算与 8 门禁放行**：`compact=True <= 72,000 B` 无损直通，超限先外置 `_index/result_full.json` 与 `_index/library_full.json` 再显着性保真（0 顶层非空数组清零）。
6. **简报与恢复闭环**：8 项门禁重算后签发，`final_reply_brief.md <= 400 tokens`；支持受管副本事务物化与 `--rollback --verify`。

Before/After 反例（合成库 `protocol_v1_superseded.md` vs `protocol_v2_current.md`）：

| 场景 | Before（朴素基线） | After（本 Skill） |
|---|---|---|
| 漂移阈值 | 混淆取首条，把旧版 `12 units` 当现行 | 隔离 `v1`，仅引 `v2`：`Drift threshold is 8 units.` |
| 校准规则 | 误引 `Operators may skip calibration.` | 标 `historical_fact` 并提示 `v2: may not skip` |
| 参考区污染 | 命中参考文献 `88 units` 混入正文 | 默认隔离参考区与 CSL-JSON 书目，仅线索可查 |
| 缺证提问 | 强行拼凑误差分布结论 | 拒答 `insufficient_evidence` 并列缺件清单 |

`partial` 降级示例：`qa_report.md` 被篡改时 Gate 6 失败，`result.json` 仍保留 4 条答案与 6 条引句，状态降为 `partial`，`uncertainty.blocking_issues` 与简报诚实记录失败原因。

## 好效果

**仅本地合成验证，不代表官方测试集得分。**

本地复现门禁与指纹：默认与纯标准库演练各盘点 8 个非控制文件，得 6 条谱系、4 问全覆盖、7 条陈述、6 条核验引句；8/8 门禁全部通过，副本回滚核对原件摘要一致。

本地合成配对探针（同一语料、同一正则、同一每轮首条命中预算）：

| 指标 | 朴素基线 | 本 Skill |
|---|---:|---:|
| 现行版本首条引用正确 | 3/5 | 5/5 |
| 已接收摘录中逐字匹配 | 6/12 | 6/6 |
| 未混入参考区的查询 | 7/9 | 9/9 |
| 缺证查询正确拒答 | 2/4 | 4/4 |
| 权限与扫描边界识别 | 1/2 | 2/2 |
| 检索轮次与重放一致 | 9 轮，9/9 | 9 轮，9/9 |

引句测试为 6 条真实摘录各配 1 条尾部篡改，机检拒收全部 6 条篡改；上述对照仅衡量局部检索与核验规则，不外推至官方隐藏测试集或真实复杂 PDF 解析精度。
