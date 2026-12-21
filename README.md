# Source-linked Research QA · V4

面向本地科研档案的多格式盘点、版本谱系管理与可核验证据问答 Skill。支持标准与嵌套 `materials_dir` 目录自动探测、控制目录隔离、多格式字段规范化与 `<=72KB` 无损/显着性保真出包。无需联网、服务账户或第三方强依赖，Python 3.9+ 标准库即可运行。

## 60 秒开箱复现

在包根（含 `SKILL.md` 的目录）执行：

```sh
python3 -B examples/run_minimal_demo.py
python3 -B examples/run_minimal_demo.py --keep-out /tmp/s7-demo
python3 -B examples/run_minimal_demo.py --stdlib-only --keep-out /tmp/s7-demo-stdlib
python3 -B scripts/self_check.py --strict-github
```

- `--keep-out` 指向新建或空目录（建议位于包外），运行后保留 `input`/`work`/`output` 并在 JSON 输出 `kept_dir` 与关键产物路径；`--dest` 仍兼容。
- 正式工单通过单入口 `scripts/skill_runner.py run-auto --work "$W" --input "$I" --output "$O"` 一键直通盘点、谱系、检索日志、自动语义初稿、契约编译与 8 项一致性门禁；按需用 `inspect` / `plan --review-overlay` / `run-auto --resume-from reconcile --payload` 精修。

## 核心架构与多格式能力

| 模块 | 核心职责 |
|---|---|
| `scripts/skill_runner.py` | 无状态单入口状态机（`bootstrap`/`inventory`/`inspect`/`plan`/`execute`/`reconcile`/`compile`/`audit`/`status`/`run-auto`），支持父级 `case.json` 向上探测与自动语义初稿 |
| `scripts/common.py` | 多格式解析与字段规范化：PubMed/JATS XML（区分 `ArticleTitle` 与刊名、剥离作者 `Affiliation`）、BibTeX、RIS、NBIB、CSL-JSON、LaTeX `.tex`、HTML `<meta>`、DOCX、CSV/TSV、PDF（多后端降级与纯标准库解析）、`verify_prose_numbers` 散文数字校验 |
| `scripts/vault_inventory.py` | 不跟随软链接的 6 维度盘点、控制文件隔离、嵌套 `materials_dir` 扫描、`--exclude` 联动、分块与参考区隔离 |
| `scripts/version_and_diff.py` | SHA-256 副本归并、行政表/元数据版本谱系、段落数值与否定差异比较、受控 `review_overlay` 裁决、事务物化与 `--rollback --verify` |
| `scripts/qa_auditor.py` | `S1..Sn` 独立一句一义、逐引文版本效力与四级坐标核验、多引文不连坐、`unknown` 诚实拒答边界校验、`ErrorAccumulator` 聚合诊断 |
| `scripts/contract_compiler.py` | 开放/封闭/兜底契约自适应投影、`compact=True <= 72,000 B` 无损直通与 `_index/result_full.json` 分层保真（0 顶层非空数组清零）、`<=400 tokens` 简报编译 |
| `scripts/consistency_auditor.py` | 8 项门禁重算放行（输入/分块/契约/问答重算/双 CSV/正文句链/重放轨迹/简报状态）并同步刷新 `state.json` 与 `partial_diagnostics.json` |

## 3 步替换成自己的输入

1. 准备只读输入目录 `$I`（包含文献、表格、`ADMIN_VERSION_NOTES.md` 或 `references.bib`/`csl.json`，以及 `case.json` 和可选 `task.md`；若 `$I` 为嵌套 `materials_dir`，可将 `case.json`/`task.md` 放在上级目录）。
2. 指定独立的 `$W` 与 `$O` 目录（不得互相包含），运行：`python3 -B scripts/skill_runner.py run-auto --work "$W" --input "$I" --output "$O"`。
3. 如 `status` 提示未解版本冲突或需精修个别问题，写 `$W/review_overlay.json` 或 `$W/qa_draft.json` 后用 `--resume-from reconcile --payload "$W/qa_draft.json"` 重审放行。

**注意**：`config/*.yaml` 采用严格 JSON 子集写法，修改规则配置时请保持合法 JSON/YAML 格式；`examples/sample_outputs/` 仅作合成示例参考，不得在正式工单中直接抄用。

## 异常保留与可信边界

- 遇到目录不可读、权限受限、扫描件无文本层、加密/损坏 PDF、XML 破损或未解版本冲突时，门禁不会伪造 `complete`，而是保留已核内容与阻断详情降级输出合法 `partial` 产物。
- 80–120 份大包下，先判定 `compact=True <= 72,000 B` 无损直通；若仍超限则外置 `$O/_index/result_full.json` 与 `_index/library_full.json` 并按显着性保真，确保逐字引句与跨记录引用完整。
