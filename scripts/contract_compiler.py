"""Render a reviewable candidate, preserving the complete payload while gates run."""

import argparse
import copy
import json
from pathlib import Path

from common import (
    TraceLogger,
    arr,
    closed,
    compact,
    csv_text,
    discover_output_contract,
    hashfile,
    load,
    obj,
    project_to_contract,
    properties,
    readlines,
    set_status_alias,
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


def downgrade(result, failures, schema):
    out = copy.deepcopy(result)
    set_status_alias(out, schema, True)
    for k in ("uncertainty", "change_records", "blocking_issues"):
        if closed(schema) and k not in properties(schema):
            continue
        v = out.get(k)
        if k == "blocking_issues":
            out[k] = unique(arr(v) + failures)
        elif isinstance(v, dict):
            v["blocking_issues"] = failures
        elif isinstance(v, str):
            out[k] = v + " blocking_issues " + str(failures)
        else:
            out[k] = arr(v) + [dict(blocking_issues=failures)]
    return out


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
    rows += ["", "## 5 证据缺口与冲突"]
    for k, v in unc.items():
        rows.append("- " + k + " · " + json.dumps(v, ensure_ascii=False))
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
    errors.extend(validate_against_contract(result, schema, notes))
    unc.update(advisory_issues=unique(notes), blocking_issues=unique(errors))
    if "uncertainty" in result:
        result["uncertainty"] = unc
    report = render(inv, g, audit, body, append, unc)
    brief = [
        "# " + str(inv["case_id"]),
        "以最终门禁为准，未签发前请勿采用。",
        f"{summary['files']} 项资料，{summary['citations']} 条引句。",
    ]
    for a in audit["answers"]:
        brief += ["", a["question_id"] + " · " + a["uncertainty_level"] + " · " + a["answer_status"]]
        brief.extend("- " + s["id"] + " " + s["text"] for s in a["statements"])
        brief.append(json.dumps(a["actionable_boundary"], ensure_ascii=False))
    if errors:
        brief.append("暂勿采用 " + str(errors))
    return dict(
        result=result,
        report=report,
        brief=compact("\n".join(brief)) + "\n",
        uncertainty=unc,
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
    write(o / "qa_report.md", c["report"])
    write(o / "final_reply_brief.md", c["brief"])
    for path, data in csvs(load(w / "version_graph.json"), load(w / "qa_audit.json")).items():
        write(o / path, data)
    TraceLogger(w).log("contract_compiler", c, c["audit_sha256"], vars(a))
    write(o / "tool_trace.json", readlines(w / "tool_trace.jsonl"))
    print("pending gates", c["blocking_issues"])


if __name__ == "__main__":
    main()
