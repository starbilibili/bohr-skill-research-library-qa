"""Render a reviewable candidate, preserving the complete payload while gates run."""

import argparse
import json
from pathlib import Path

from common import (
    TraceLogger,
    arr,
    compact,
    csv_text,
    discover_output_contract,
    downgrade_result,
    field,
    hashfile,
    load,
    obj,
    project_to_contract,
    prune_to_schema,
    readlines,
    string,
    unique,
    validate_against_contract,
    write,
)
from qa_auditor import cell, statement_line

MANIFEST = "doc_id path role extension depth size mode sha256 status extractor metadata version_id version_status lineage_id representative aliases version_evidence replaced_by bibliography issues".split()
EVIDENCE = "question_id statement_id path sha256 doc_id version_id version_status page section paragraph line_start line_end anchor quote".split()


def csvs(g, audit):
    return {
        "evidence_citations.csv": csv_text(audit["citations"], EVIDENCE),
        "library_manifest.csv": csv_text(g["documents"], MANIFEST),
    }


downgrade = downgrade_result


def conflict_line(entry):
    entry = obj(entry)
    parts = [string(entry.get("kind")) or "conflict"]
    if entry.get("doc_id"):
        parts.append(str(entry["doc_id"]))
    if arr(entry.get("fields")):
        parts.append("字段 " + ",".join(map(str, arr(entry["fields"]))))
    evidence = entry.get("evidence")
    snippets = []
    for item in evidence if isinstance(evidence, list) else [evidence]:
        if isinstance(item, dict):
            snippets.append(
                " ".join(str(k) + "=" + cell(str(v))[:120] for k, v in item.items())
            )
        elif item is not None:
            snippets.append(cell(item))
    if snippets:
        parts.append("证据 " + "；".join(snippets))
    return "- " + " · ".join(parts)


def render(inv, g, audit, body, append, unc):
    rows = [
        "# 科研知识库问答 · " + str(inv["case_id"]),
        "",
        "## 1 范围与目录",
        f"已发现 {len(g['documents'])} 项。文件指纹与权限见 library_manifest.csv。",
        "",
        "| 文件 | 路径 | 版本 | 效力 | 读取 |",
        "|---|---|---|---|---|",
    ]
    for d in g["documents"]:
        rows.append(
            "| "
            + " | ".join(cell(d[k]) for k in ("doc_id", "path", "version_id", "version_status", "status"))
            + " |"
        )
    rows += ["", "## 2 版本与修订", "\x60\x60\x60mermaid", "graph LR"]
    for d in g["documents"]:
        rows.append(f"""  {d["doc_id"]}["{d["doc_id"]} · {d["version_id"]} · {d["version_status"]}"]""")
    for lin in g["lineages"]:
        for e in lin["edges"]:
            rows.append(f"  {e['from']} -->|{e['relation']}| {e['to']}")
    rows += ["\x60\x60\x60", ""]
    for diff in g["version_diffs"]:
        for c in diff["changes"]:
            flags = [k for k in ("numeric_changed", "threshold_changed", "negation_changed") if c[k]]
            rows.append(
                f"- {diff['lineage_id']} {c['kind']} {' '.join(flags)} "
                + " → ".join(
                    str(x["anchor"] or "∅") + " " + cell(x["snippet"]) for x in (c["before"], c["after"])
                )
            )
    rows += ["", "## 3 逐问结论与行动边界", compact(body), ""]
    for a in audit["answers"]:
        rows += [
            "### " + a["question_id"] + " " + a["question"],
            a["answer_status"] + " · " + a["uncertainty_level"],
        ]
        for k, v in a["actionable_boundary"].items():
            rows.append("- " + k + " · " + str(v))
    rows += [
        "",
        "## 4 逐句证据链" + ("" if audit["verified"] else "（未通过，勿采用）"),
        "",
        "| 问题 | ID | 论断 | 类型 | 版本效力 | 置信 | 坐标 | 修订说明 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    if append or not body:
        rows.extend(statement_line(s) for s in audit["claims"] if statement_line(s) not in body.splitlines())
    rows += ["", "### 原文摘录"]
    for c in audit["citations"]:
        rows.append(
            "- "
            + c["statement_id"]
            + " "
            + cell(c["path"])
            + " "
            + c["anchor"]
            + " “"
            + cell(c["quote"])
            + "”"
        )
    rows += ["", "## 5 证据缺口与冲突", "### 5.1 阻塞问题"]
    blocking = arr(unc.get("blocking_issues"))
    rows.extend("- " + cell(x) for x in blocking) if blocking else rows.append("- 无")
    rows += ["", "### 5.2 版本与元数据冲突"]
    conflicts = arr(unc.get("conflicts"))
    rows.extend(conflict_line(x) for x in conflicts) if conflicts else rows.append("- 无")
    rows += [
        "",
        "### 5.3 逐问行动边界",
        "",
        "| 问题 | 等级 | 可推进 | 需确认 | 范围限制 | 缺件/受阻 |",
        "|---|---|---|---|---|---|",
    ]
    for boundary in arr(unc.get("boundaries")):
        details = obj(boundary.get("details"))
        missing = details.get("missing_or_blocked_materials")
        missing_text = (
            "；".join(map(str, arr(missing))) if isinstance(missing, list) else str(missing or "")
        )
        rows.append(
            "| "
            + " | ".join(
                cell(x)
                for x in (
                    boundary.get("id", ""),
                    boundary.get("level", ""),
                    details.get("can_proceed") or "—",
                    details.get("needs_confirmation") or "—",
                    details.get("scope_limitations") or "—",
                    missing_text or "—",
                )
            )
            + " |"
        )
    rows += ["", "### 5.4 非阻塞告警与范围"]
    advisory = arr(unc.get("advisory_issues"))
    rows.extend("- " + cell(x) for x in advisory) if advisory else rows.append("- 无")
    rows.append("- 范围 · " + cell(unc.get("scope") or "local indexed evidence only"))
    rows += [
        "",
        "## 6 重放与恢复",
        "按 tool_trace.json 中 replay_cmd 的顺序在同一输入快照上重放。按 SHA-256 核对文件。权限或文本层恢复后从盘点重建。",
        "物化时先核对 _audit/operations.jsonl，再对本次输出执行 --rollback --verify。",
    ]
    return compact("\n".join(rows)) + "\n"


def compile_candidate(w, case, body, append, overrides):
    inv = load(w / "vault_inventory.json")
    g = load(w / "version_graph.json")
    audit = load(w / "qa_audit.json")
    notes = inv["advisory_issues"] + g.get("advisory_issues", []) + audit["advisory_issues"]
    errors = inv["blocking_issues"] + audit["blocking_issues"]
    if g["ungrounded_rejected"]:
        errors.append("ungrounded_rejected")
    if g["conflicts"]:
        errors.append("unresolved version conflicts")
    schema = discover_output_contract(case, notes)
    summary = dict(
        files=len(g["documents"]),
        lineages=len(g["lineages"]),
        questions=audit["coverage"],
        claims=len(audit["claims"]),
        citations=len(audit["citations"]),
    )
    unc = dict(
        scope="local indexed evidence only",
        blocking_issues=errors,
        advisory_issues=notes,
        conflicts=g["conflicts"],
        boundaries=[
            dict(id=a["question_id"], level=a["uncertainty_level"], **{"details": a["actionable_boundary"]})
            for a in audit["answers"]
        ],
    )
    base = dict(
        case_id=inv["case_id"],
        summary=summary,
        answers=audit["answers"],
        sources=audit["citations"],
        library_manifest=g["documents"],
        inventory_6_dimensions=inv["inventory_6_dimensions"],
        lineages=g["lineages"],
        version_diffs=g["version_diffs"],
        links=g["links"],
        uncertainty=unc,
        change_records=[
            dict(
                action="index",
                case_sha256=inv["case_sha256"],
                task_sha256=inv["task_sha256"],
                review=g["accepted_reviews"],
                rejected=g["ungrounded_rejected"],
                recovery="replay tool_trace.json after restoring access or text layers",
            )
        ],
    )
    base["inventory_6_dimensions"]["version_differences"] = g["version_diffs"]
    extra = dict(
        qa_answers=audit["answers"],
        questions=inv["questions"],
        evidence=audit["citations"],
        citations=audit["citations"],
        claims=audit["claims"],
        manifest=g["documents"],
        files=g["documents"],
        documents=g["documents"],
        inventory=base["inventory_6_dimensions"],
        version_graph=g,
        conflicts=g["conflicts"],
        main_result=audit["answers"],
        result=audit["answers"],
        exceptions=errors,
    )
    protected = set(base) | {"status", "blocking_issues", "qa_answers", "evidence", "citations", "claims"}
    collisions = sorted(k for k in overrides if k in protected and overrides[k] != "$." + k)
    if collisions:
        errors.append("protected projection: " + ",".join(collisions))
    result = project_to_contract(
        schema, base, extra, {k: v for k, v in overrides.items() if k not in protected}, notes
    )
    candidate_unc = unc
    if "uncertainty" in result:
        candidate_unc = prune_to_schema(unc, field(schema, "uncertainty"), schema)
        result["uncertainty"] = candidate_unc
    errors.extend(validate_against_contract(result, schema, notes))
    report_unc = dict(unc, advisory_issues=unique(notes), blocking_issues=unique(errors))
    report = render(inv, g, audit, body, append, report_unc)
    brief = [
        "# " + str(inv["case_id"]) + " · 科研执行摘要",
        f"{summary['files']} 项资料，{summary['citations']} 条引句，"
        f"{summary['questions']['matched']}/{summary['questions']['expected']} 题已核。",
    ]
    for a in audit["answers"]:
        brief += ["", "## " + a["question_id"] + " · " + a["answer_status"] + " · " + a["uncertainty_level"]]
        brief.extend("- " + s["id"] + " " + s["text"] for s in a["statements"])
        boundary = obj(a["actionable_boundary"])
        for label, key in (("可推进", "can_proceed"), ("需确认", "needs_confirmation"), ("范围", "scope_limitations")):
            value = string(boundary.get(key))
            if value:
                brief.append("- " + label + "：" + cell(value))
        missing = boundary.get("missing_or_blocked_materials")
        missing_items = arr(missing) if isinstance(missing, list) else ([missing] if string(missing) else [])
        if missing_items:
            brief.append("- 缺件：" + "；".join(cell(x) for x in missing_items))
    brief += ["", "复核：qa_report.md · evidence_citations.csv · library_manifest.csv · tool_trace.json"]
    if errors:
        brief.append("阻塞：" + "；".join(cell(x) for x in unique(errors)))
    return dict(
        result=result,
        report=report,
        brief=compact("\n".join(brief)) + "\n",
        uncertainty=candidate_unc,
        blocking_issues=unique(errors),
        advisory_issues=unique(notes),
        audit_sha256=hashfile(w / "qa_audit.json"),
        version_graph_sha256=hashfile(w / "version_graph.json"),
        inventory_sha256=hashfile(w / "vault_inventory.json"),
        case_id=inv["case_id"],
        params=dict(body=body, append=append, overrides=overrides),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("work", "case", "output", "draft-report"):
        p.add_argument("--" + key, type=Path, required=key != "draft-report")
    p.add_argument("--projection")
    p.add_argument("--append-missing-claims", action="store_true")
    a = p.parse_args()
    w = a.work
    o = a.output
    overrides = (
        (json.loads(a.projection) if a.projection.lstrip().startswith("{") else load(a.projection))
        if a.projection
        else {}
    )
    case = load(a.case)
    c = compile_candidate(
        w,
        case,
        a.draft_report.read_text("utf8") if a.draft_report else "",
        a.append_missing_claims,
        obj(overrides),
    )
    write(w / "candidate.json", c)
    write(
        o / "result.json",
        downgrade(c["result"], c["blocking_issues"] + ["pending gates"], discover_output_contract(case)),
    )
    write(
        w / "validation.json",
        dict(
            stage="compile",
            blocking_issues=c["blocking_issues"],
            advisory_issues=c["advisory_issues"],
        ),
    )
    write(o / "qa_report.md", c["report"])
    write(o / "final_reply_brief.md", c["brief"])
    for path, data in csvs(load(w / "version_graph.json"), load(w / "qa_audit.json")).items():
        write(o / path, data)
    TraceLogger(w).log("contract_compiler", c, c["audit_sha256"], vars(a))
    write(o / "tool_trace.json", readlines(w / "tool_trace.jsonl"))
    print("pending gates", c["blocking_issues"])


if __name__ == "__main__":
    main()
