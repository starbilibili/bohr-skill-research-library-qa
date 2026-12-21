"""Recompute all eight gates. Never replace an intact payload with an empty result."""

import argparse
import sys
from pathlib import Path

from common import (
    _serialize_json,
    arr,
    closed,
    discover_output_contract,
    hashfile,
    load,
    obj,
    properties,
    readlines,
    signature,
    unique,
    validate_against_contract,
    write,
)
from contract_compiler import compile_candidate, csvs, downgrade
from harness_core.bounded_io import BRIEF_MAX_TOKENS, compile_final_reply_brief, estimate_tokens, now_utc_iso
from harness_core.skill_runner import StateManager
from inspect_library import retrieve
from qa_auditor import audit, cell
from vault_inventory import scan
from version_and_diff import build


def require(condition, msg):
    if not condition:
        raise ValueError(msg)


def signed_brief(c, report):
    status = report.get("status", "partial")
    findings = arr(c.get("brief_findings")) or [
        ln[2:].strip() for ln in str(c.get("brief") or "").splitlines() if ln.startswith("- ")
    ]
    gaps = arr(report.get("blocking_issues")) or arr(c.get("brief_warnings")) or arr(c.get("advisory_issues"))
    next_cmd = (
        ""
        if status == "complete"
        else "python3 -B \"$S/scripts/skill_runner.py\" audit --work \"$W\" --case \"$I/case.json\" --output \"$O\""
    )
    return compile_final_reply_brief(
        status=status,
        deliverables=["result.json", "qa_report.md", "evidence_citations.csv", "library_manifest.csv", "tool_trace.json"],
        findings=findings,
        warnings_or_gaps=gaps,
        next_cmd=next_cmd,
        max_tokens=BRIEF_MAX_TOKENS,
        max_chars=880,
    )


def check(w, o, case_path):
    gates = {}
    failures = []
    c = {}
    schema = {}

    def gate(n, fn):
        try:
            fn()
            gates[str(n)] = {"passed": True}
        except Exception as exc:
            msg = f"Gate {n} {type(exc).__name__} {exc}"
            failures.append(msg)
            gates[str(n)] = {"passed": False, "reason": msg}

    try:
        c = load(w / "candidate.json")
        case = load(case_path)
        schema = discover_output_contract(case)
        inv = load(w / "vault_inventory.json")
        g = load(w / "version_graph.json")
        qa = load(w / "qa_audit.json")
        chunks = readlines(w / "chunks.json")

        def inventory():
            for name, file in [
                ("inventory", "vault_inventory"),
                ("version_graph", "version_graph"),
                ("audit", "qa_audit"),
            ]:
                require(hashfile(w / (file + ".json")) == c[name + "_sha256"], name + " drift")
            require(
                c["case_id"] == inv["case_id"] and hashfile(case_path) == inv["case_sha256"], "case drift"
            )
            if inv["task_path"]:
                require(hashfile(inv["task_path"]) == inv["task_sha256"], "task drift")
            files, dirs, _, __ = scan(
                Path(inv["input_root"]), set(map(Path, inv["controls"])), inv["exclude"]
            )

            def snap(rows):
                return [(r["path"], r["mode"], r["sha256"]) for r in rows]

            require(
                dirs == inv["directories"] and snap(files) == snap(inv["documents"]) == snap(g["documents"]),
                "input drift",
            )
            require(
                (o / "library_manifest.csv").read_bytes() == csvs(g, qa)["library_manifest.csv"].encode(),
                "manifest conservation",
            )

        gate(1, inventory)

        def graph():
            require(hashfile(w / "pages.json") == inv["pages_sha256"], "pages drift")
            rebuilt, rows = build(inv, load(w / "pages.json"), load(w / "overlay.json"))
            require(rebuilt == g and rows == chunks, "graph or chunk drift")
            for lin in g["lineages"]:
                for e in lin["edges"]:
                    require(lin["members"].index(e["from"]) < lin["members"].index(e["to"]), "cycle")
            body = {x["anchor"] for x in chunks if not x["in_references"]}
            require(all(r["anchor"] in body for r in qa["citations"]), "reference contamination")

        gate(2, graph)

        def contract():
            result = c["result"]
            errors = validate_against_contract(result, schema, [])
            require(not errors, str(errors))
            require(
                not any(x.startswith("protected projection") for x in c["blocking_issues"]),
                "reserved projection",
            )
            rebuilt = compile_candidate(w, case, **c["params"])
            compacted = set(arr(rebuilt.get("compacted_fields")))
            require(bool(c.get("offloaded", False)) == bool(rebuilt.get("offloaded", False)), "offload flag mismatch")
            require(arr(c.get("compacted_fields")) == arr(rebuilt.get("compacted_fields")), "compacted fields mismatch")
            use_compact = bool(c.get("compact_json"))
            require(
                len(_serialize_json(result, compact=use_compact).encode("utf-8")) <= 72000
                and len((o / "result.json").read_bytes()) <= 72000,
                "result size exceeds 72000 bytes",
            )
            full_result = None
            if rebuilt.get("offloaded"):
                full_path = o / "_index" / "result_full.json"
                require(full_path.is_file(), "missing result_full.json")
                full_result = load(full_path)
            for key, expected in [
                ("answers", qa["answers"]),
                ("sources", qa["citations"]),
                ("uncertainty", c["uncertainty"]),
            ]:
                if key in compacted and full_result is not None:
                    if key in full_result:
                        require(full_result[key] == expected, "audited field drift " + key)
                elif key in result:
                    require(result[key] == expected, "audited field drift " + key)
            if not closed(schema) or "case_id" in properties(schema):
                require(result.get("case_id") == inv["case_id"], "case_id")
            require(rebuilt["result"] == result, "projection mismatch")
            on_disk = load(o / "result.json")
            require(
                on_disk in (result, downgrade(result, c["blocking_issues"] + ["pending gates"], schema))
                or (
                    (w / "gate_report.json").exists()
                    and on_disk == downgrade(result, load(w / "gate_report.json")["blocking_issues"], schema)
                ),
                "unexpected published payload",
            )

        gate(3, contract)

        def answers():
            data = load(w / "audit_input.json")
            draft = load(data["draft_path"])
            qs = load(data["questions_path"]) if data["questions_path"] else inv["questions"]
            require(draft == data["draft"] and qs == data["questions"], "draft changed")
            again = audit(inv, g, chunks, draft, qs)
            require(again == qa and again["verified"], "reaudit failed " + str(again["blocking_issues"]))

        gate(4, answers)

        def tables():
            for name, text in csvs(g, qa).items():
                require((o / name).read_bytes() == text.encode(), name + " drift")

        gate(5, tables)

        def report():
            md = (o / "qa_report.md").read_text("utf8")
            require(md == c["report"], "report drift")
            for s in qa["claims"]:
                terms = [s["id"], cell(s["text"])] + [x["anchor"] for x in s["citations"][:12]]
                require(
                    any(all(t in line for t in terms) for line in md.splitlines()),
                    "sentence missing " + s["id"],
                )

        gate(6, report)

        def trace():
            logged = readlines(w / "tool_trace_log.json")
            rows = load(o / "tool_trace.json")
            require(rows and logged[: len(rows)] == rows, "trace prefix")
            require(
                all(r["tool"] in ("library_search", "tool_runner") for r in logged[len(rows) :]),
                "rerun compiler",
            )

            def last(name):
                return max(i for i, r in enumerate(rows) if r["tool"] == name)

            start = last("vault_inventory")
            ver = last("version_and_diff")
            answer = last("qa_auditor")
            end = last("contract_compiler")
            search = max((i for i, r in enumerate(rows[:end]) if r["tool"] == "library_search"), default=-1)
            require(
                start < ver < min(search, answer) and max(search, answer) < end, "missing or unordered stages"
            )
            for i, v in [(start, inv), (ver, g), (answer, qa), (end, c)]:
                require(signature(v) == rows[i]["sha256"], "stage hash mismatch")
            for i, r in enumerate(logged):
                require(r["replay_cmd"] and r["input_sha256"] and r["sha256"], "trace fields")
                if r["tool"] == "library_search":
                    payload = load(w / "searches" / (r["sha256"] + ".json"))
                    require(
                        signature(payload) == r["sha256"] and payload["retrieval_scope"] == r["scope"],
                        "retrieval hash",
                    )
                    if i > ver:
                        require(signature([g, chunks]) == r["input_sha256"], "retrieval input drift")
                        again = retrieve(inv, g, chunks, r["params"])
                        require(all(payload[k] == v for k, v in again.items()), "retrieval replay drift")
                if r["tool"] == "tool_runner":
                    require(
                        hashfile(r["stdout"]) == r["sha256"] and hashfile(r["stderr"]) == r["stderr_sha256"],
                        "command log drift",
                    )
            write(o / "tool_trace.json", logged)

        gate(7, trace)

        def status():
            allowed = [c["brief"]]
            if (w / "gate_report.json").is_file():
                allowed.append(signed_brief(c, load(w / "gate_report.json")))
            on_disk = (o / "final_reply_brief.md").read_text("utf8")
            require(
                c["uncertainty"]
                and c["brief"].strip()
                and on_disk in allowed
                and estimate_tokens(on_disk) <= BRIEF_MAX_TOKENS,
                "missing uncertainty or brief",
            )
            require(not c["blocking_issues"] and not inv["blocking_issues"], str(c["blocking_issues"]))

        gate(8, status)
    except Exception as exc:
        failures.append("load failure " + str(exc))
    issues = unique(
        failures + ([str(v) for v in c.get("blocking_issues") or []] if isinstance(c, dict) else [])
    )
    result = obj(obj(c).get("result"))
    if not result:
        try:
            result = obj(load(o / "result.json"))
        except Exception:
            result = {"case_id": obj(c).get("case_id")}
    final = downgrade(result, issues, schema) if issues else result
    post_errors = validate_against_contract(final, schema, [])
    final_compact = bool(obj(c).get("compact_json")) or len(_serialize_json(final, compact=False).encode("utf-8")) > 72000
    write(o / "result.json", final, compact=final_compact)
    report = dict(
        status="partial" if issues else "complete",
        gates=gates,
        blocking_issues=issues,
        advisory_issues=unique(
            (obj(c).get("advisory_issues") or [])
            + (["contract_cannot_express_blockers"] if post_errors else [])
        ),
    )
    write(
        w / "validation.json",
        dict(stage="gates", result_errors=post_errors, gates=gates, blocking_issues=issues),
    )
    if isinstance(obj(c).get("brief"), str):
        write(o / "final_reply_brief.md", signed_brief(c, report))
    write(w / "gate_report.json", report)
    write(
        w / "partial_diagnostics.json",
        dict(
            case_id=obj(c).get("case_id") or result.get("case_id"),
            status="partial" if issues else "complete",
            internal_status="partial" if issues else "complete",
            stage="audit_blocked" if issues else "complete",
            blocking_issues=issues,
            advisory_issues=report["advisory_issues"],
            uncomputed_required_fields=["gate_report"] if issues else [],
            updated_at=now_utc_iso(),
        ),
    )
    mgr = StateManager(w)
    if mgr.exists():
        st = mgr.load()
        st["status"] = "partial" if issues else "complete"
        st["current_step"] = "audit"
        st["failed_step"] = "audit" if issues else None
        st["blocking_issues"] = issues[:25]
        st["advisory_issues"] = report["advisory_issues"][:20]
        if not issues:
            done = list(st.get("completed_steps") or [])
            if "audit" not in done:
                done.append("audit")
            st["completed_steps"] = done
            st["next_cmd"] = ""
            st["resume_from_hint"] = "audit"
        else:
            st["resume_from_hint"] = "audit"
        mgr.save(st)
    print(report["status"], issues)
    return 2 if issues else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("case", "work", "output"):
        parser.add_argument("--" + k, type=Path, required=True)
    a = parser.parse_args()
    sys.exit(check(a.work, a.output, a.case))
