# Source-linked Research QA · 1.0

针对本地科研档案的证据问答 Skill。输入文件、行政版本说明和书目记录先进入索引，回答只引用实际可定位的正文。支持跨版本比较、缺证说明与可验证的副本恢复。

## 从干净目录复现

下载或克隆完整作品目录，进入含 SKILL.md 的根目录。无需联网、服务账户或安装依赖。使用 Python 3.9+。

```sh
python3 -B examples/run_minimal_demo.py
python3 -B examples/run_minimal_demo.py --keep-out /tmp/s7-demo
python3 -B examples/run_minimal_demo.py --stdlib-only --keep-out /tmp/s7-demo-stdlib
python3 -B scripts/self_check.py
```

--keep-out 指向新建或已存在的空目录（建议放在包外），运行后保留 input/work/output 并在 JSON 中给出 kept_dir 与关键产物路径；--dest 仍兼容。不带参数时在临时目录运行并自动清理。对公开发布副本，可用 --strict-github 核对单行仓库链接，另需匿名人工验证可达性。

## 3 步替换成自己的输入

1. 准备三个互不嵌套的目录：输入 I（放 case.json、task.md 与获授权资料）、工作 W、输出 O。case.json 写 case_id、questions 与 output_contract。
2. 运行 `python3 -B scripts/vault_inventory.py --input "$I" --case "$I/case.json" --task "$I/task.md" --work "$W" --output "$O"`，从 "$W/qa_draft_skeleton.json" 骨架出发逐句作答。
3. 依次运行 version_and_diff、inspect_library、qa_auditor、contract_compiler、consistency_auditor（命令见下方六步执行），退出 0 即签发 complete。

## 单入口执行（Card A 推荐）

推荐使用单入口状态机 `scripts/skill_runner.py`（支持 `bootstrap`、`inventory --bootstrap`、`inspect` 分页、`plan --emit-skeleton`、`reconcile`、`compile`、`audit`、`status` 与 `run-auto --resume-from`），下方分步脚本亦保持向后兼容：

```sh
I=/input
W=/app/work
O=/app/output
python3 -B scripts/skill_runner.py inventory --bootstrap --work "$W" --input "$I" --output "$O" --case "$I/case.json"
python3 -B scripts/skill_runner.py inspect --work "$W" --skeleton-hints
# 撰写 $W/qa_draft.json（可选 $W/review_overlay.json）后一键完结：
python3 -B scripts/skill_runner.py run-auto --work "$W" --resume-from execute --payload "$W/qa_draft.json"
```

## 六步执行（兼容分脚本）

平台安装入口为 /skills/weekly-skill/SKILL.md。以下从包根目录运行，工作区由调用者独占。
先读实际任务、问题与契约，逐句起草的字段和异常处理见 SKILL.md。

```sh
I=/input
W=/app/work
O=/app/output
python3 -B scripts/vault_inventory.py --input "$I" --case "$I/case.json" --task "$I/task.md" --work "$W" --output "$O"
python3 -B scripts/version_and_diff.py --work "$W"
python3 -B scripts/inspect_library.py --work "$W" --questions-out "$W/extracted_questions.json" --limit 4
# 按问题继续 --search 或 --regex，比较 --diff，人工撰写工作区 qa_draft.json。
python3 -B scripts/qa_auditor.py --case "$I/case.json" --work "$W" --draft "$W/qa_draft.json"
python3 -B scripts/contract_compiler.py --case "$I/case.json" --work "$W" --output "$O" --append-missing-claims
python3 -B scripts/consistency_auditor.py --case "$I/case.json" --work "$W" --output "$O"
```

| 输出 | 复核用途 |
|---|---|
| result.json | 逐案契约投影，状态以最后一次门禁为准 |
| qa_report.md | 六章可编辑报告，含 Mermaid、问答和缺口 |
| evidence_citations.csv | 每条引句、文件指纹、版本、页段行 |
| library_manifest.csv | 全量文件、权限、提取器、别名与版本依据 |
| tool_trace.json | 命令、范围、输入输出摘要与检索轨迹 |
| final_reply_brief.md | 逐问结论和行动界限 |

审计工作区保留原始分块、检索快照、草稿、候选结果和 gate_report.json。重放需同一输入及草稿，异机按本地根目录调整命令。只重放可信只读命令，恢复操作另行确认。权限恢复或文件变更请另建工作区重跑。最终门禁退出 2 时保留待核结果，依据失败编号修复和重新编译。封闭契约若无法表达状态，查 gate_report.json。保管包含私有路径和原话的工作记录。

## 方法与维护

- **⚠️ config/*.yaml 实际由 json.loads 读取（JSON 子集），必须保持合法 JSON，不要改成缩进 YAML 或添加注释。** 可扩充列名、状态识别和检索词表，同步更新 schemas、资源指南和合成验证后重新建索引。
- 可选 PDF 阅读器顺序为 PyMuPDF、Poppler pdftotext、pypdf、pdfminer.six、pdfplumber，使用环境已有版本，单次上限 30 秒。末级标准库解析常见流与 ToUnicode，不能解开真实密码保护或保证复杂版面顺序。仅依据提取的行引用，扫描件需另获文本层。
- 版本匹配、段落相似度与检索属于启发式判断。近似标题、同名文件、歧义日期和数值的语义仍需人工核查。脚本不生成科学结论。
- 契约支持本地引用、组合分支及常用类型、枚举、范围和长度约束。未支持的注解提示人工复核，非完整 JSON Schema 实现。必要时用 --projection 映射自定义字段。
- 仅在可信本地环境处理获授权资料。工具包装器执行传入命令，参数会记录。CSV 按纯文本导入，关闭公式执行。未接入外部数据库、出版商、OCR 或语义模型服务。
- 许可证见 LICENSE。最小合成示例与脚本随包提供。
