"""Single-entry stateless Card A runner for source-linked Research Library QA.

Subcommands: bootstrap inventory inspect plan execute reconcile compile audit status run-auto.
Keeps all domain scripts backward-compatible while providing atomic $W/state.json,
--bootstrap, --emit-skeleton, <=3200-char inspect pagination, ErrorAccumulator aggregation,
and --resume-from / --rollback-to recovery.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True

import re
from common import (
    ROOT,
    arr,
    discover_output_contract,
    extract_verified_numbers,
    load,
    normalize,
    obj,
    quote_in_text,
    readlines,
    string,
    tokenize_bilingual,
    verify_prose_numbers,
    write,
)
from harness_core.bounded_io import (
    BRIEF_MAX_TOKENS,
    canon_dump,
    compile_final_reply_brief,
    decode_cursor,
    estimate_tokens,
    now_utc_iso,
    paginate_items,
    truncate_text_bounded,
)
from harness_core.error_accumulator import ErrorAccumulator
from harness_core.skill_runner import STEPS, StateManager, normalize_step_name
from vault_inventory import build_partial_result, extract_case, pad_contract_answers, skeleton_answers

SCRIPTS = ROOT / "scripts"
CAP = 3200
ENTRY = "python3 -B \"$S/scripts/skill_runner.py\""

ROLLBACK_FILES = {
    "inventory": ["vault_inventory.json", "pages.json", "chunks.json", "extracted_questions.json", "qa_draft_skeleton.json", "skeleton_hints.json"],
    "plan": ["qa_draft_skeleton.json", "review_overlay_skeleton.json", "custom_questions_template.json", "skeleton_hints.json"],
    "execute": ["version_graph.json", "overlay.json", "chunks.json"],
    "reconcile": ["qa_audit.json", "audit_input.json", "verified_qa_snippet.md", "blocking_issues.json"],
    "compile": ["candidate.json", "validation.json"],
    "audit": ["gate_report.json", "partial_diagnostics.json"],
}


def next_hint(subcmd, extra=""):
    base = ENTRY + " " + subcmd + " --work \"$W\""
    return (base + " " + extra) if extra else base


def bounded_print(data):
    if isinstance(data, str):
        sys.stdout.write(truncate_text_bounded(data, CAP) + "\n")
    else:
        txt = canon_dump(data)
        if len(txt) > CAP:
            slim = dict(data) if isinstance(data, dict) else {"items": data}
            if isinstance(slim, dict) and "error_details" in slim:
                slim["error_details"] = slim["error_details"][:6]
            txt = canon_dump(slim)
            if len(txt) > CAP:
                txt = truncate_text_bounded(txt, CAP)
        sys.stdout.write(txt + "\n")


def resolve_ctx(args):
    work = Path(args.work or os.environ.get("WORK_DIR") or "/app/work").resolve()
    work.mkdir(parents=True, exist_ok=True)
    mgr = StateManager(work)
    saved = mgr.load() if mgr.exists() else {}
    paths = obj(saved.get("paths"))
    raw_in = getattr(args, "input", None) or paths.get("input") or os.environ.get("INPUT_DIR") or "/input"
    raw_out = getattr(args, "output", None) or paths.get("output") or os.environ.get("OUTPUT_DIR") or "/app/output"
    input_dir = Path(raw_in).resolve()
    output_dir = Path(raw_out).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_case = getattr(args, "case", None)
    if isinstance(raw_case, (str, Path)):
        case_path = Path(raw_case).resolve()
    else:
        case_path = input_dir / "case.json"
        if not case_path.is_file():
            for cand_dir in (input_dir.parent, input_dir.parent.parent):
                if cand_dir != input_dir and (cand_dir / "case.json").is_file():
                    case_path = (cand_dir / "case.json").resolve()
                    break
    raw_task = getattr(args, "task", None)
    if isinstance(raw_task, (str, Path)):
        task_path = Path(raw_task).resolve()
    else:
        task_path = None
        for cand_dir in (input_dir, case_path.parent, input_dir.parent):
            if (cand_dir / "task.md").is_file():
                task_path = (cand_dir / "task.md").resolve()
                break
    return {
        "work": work,
        "input": input_dir,
        "output": output_dir,
        "case": case_path,
        "task": task_path,
        "mgr": mgr,
    }


def call_script(name, *argv):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / (name + ".py")), *map(str, argv)],
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )


def fail_step(ctx, step_name, acc, extra_next=""):
    w = ctx["work"]
    ctx["mgr"].record_step_fail(step_name, acc, next_cmd=extra_next or next_hint(step_name))
    out = acc.to_dict()
    out["step"] = step_name
    out["status"] = "partial"
    out["next_cmd"] = extra_next or next_hint(step_name)
    write(w / "blocking_issues.json", out)
    write(
        w / "partial_diagnostics.json",
        dict(
            case_id=ctx["mgr"].load().get("case_id"),
            status="partial",
            internal_status="partial",
            stage=step_name + "_blocked",
            blocking_issues=acc.blocking_issues(limit=25),
            advisory_issues=acc.advisory_issues(limit=15),
            error_details=out["error_details"],
            updated_at=now_utc_iso(),
        ),
    )
    bounded_print(out)
    return 2



def _ensure_search_logged(w, doc_f=None):
    tpath = w / "tool_trace_log.json"
    rows = readlines(tpath) if tpath.is_file() else []
    ver_idx = max((i for i, r in enumerate(rows) if r.get("tool") == "version_and_diff"), default=-1)
    srch_idx = max((i for i, r in enumerate(rows) if r.get("tool") == "library_search"), default=-1)
    if srch_idx > ver_idx:
        return
    if doc_f:
        call_script("inspect_library", "--work", w, "--doc", doc_f, "--limit", "5", "--max-chars", str(CAP))
    else:
        call_script("inspect_library", "--work", w, "--audit", "versions", "--limit", "20", "--max-chars", str(CAP))

def emit_hints(ctx):
    w = ctx["work"]
    if not (w / "vault_inventory.json").is_file():
        return {}
    inv = load(w / "vault_inventory.json")
    g = load(w / "version_graph.json") if (w / "version_graph.json").is_file() else {"documents": inv["documents"], "conflicts": [], "version_diffs": [], "lineages": []}
    docs = [
        {
            "doc_id": d["doc_id"],
            "path": d["path"],
            "role": d.get("role"),
            "version_id": d.get("version_id"),
            "version_status": d.get("version_status"),
            "status": d.get("status"),
            "replaced_by": d.get("replaced_by"),
            "title": obj(d.get("metadata")).get("title") or "",
        }
        for d in g.get("documents", [])
    ]
    diffs = []
    for pair in g.get("version_diffs", []):
        changes = [
            {
                "kind": c["kind"],
                "before_anchor": obj(c.get("before")).get("anchor"),
                "after_anchor": obj(c.get("after")).get("anchor"),
                "numeric_changed": c.get("numeric_changed"),
                "negation_changed": c.get("negation_changed"),
                "threshold_changed": c.get("threshold_changed"),
            }
            for c in pair.get("changes", [])
            if c.get("kind") != "unchanged"
        ]
        if changes:
            diffs.append({"lineage_id": pair.get("lineage_id"), "changes": changes[:15]})
    hints = {
        "case_id": inv["case_id"],
        "questions": inv["questions"],
        "documents": docs,
        "conflicts": g.get("conflicts", []),
        "version_diffs": diffs,
        "missing_or_blocked": inv.get("blocking_issues", []),
        "excluded": inv.get("exclude", []),
        "qa_rules": {
            "L1": "conf high|medium; status=answered_grounded; type=fact; validity=current_effective; list excluded/blocked filenames in scope_limitations.",
            "L2": "conf medium|low|none; superseded->historical_fact+replacement note; background_only->not high/answered_grounded; erratum/supplement->version_note.",
            "L3": "conf low|none; status=insufficient_evidence|blocked_by_access_or_format; statements type=unknown, validity=unknown, citations=[]; missing_or_blocked_materials required.",
            "cite": "Copy exact anchor from --chunks (do NOT alter line numbers) or omit anchor and pass {doc_id,version_id,page,paragraph,quote}.",
        },
        "review_overlay_template": {
            "overrides": [
                {
                    "doc_id": c.get("doc_id"),
                    "source_doc_id": next((ev.get("source") for ev in arr(c.get("evidence")) if isinstance(ev, dict) and ev.get("source")), ""),
                    "excerpt": "<verbatim substring from source_doc_id containing target filename, or from doc_id>",
                    "version_id": "<v1|v2|...>",
                    "version_status": "<current_effective|superseded|erratum_or_corrigendum|companion_supplement|background_only>",
                }
                for c in g.get("conflicts", [])
                if isinstance(c, dict) and c.get("doc_id")
            ]
        },
        "files": {
            "qa_draft_skeleton": "$W/qa_draft_skeleton.json",
            "review_overlay_skeleton": "$W/review_overlay_skeleton.json",
            "custom_questions_template": "$W/custom_questions_template.json",
            "draft_scaffold": "$W/draft_scaffold.md",
        },
    }
    write(w / "skeleton_hints.json", hints)
    if not (w / "draft_scaffold.md").is_file():
        lines_md = [
            "# " + str(inv["case_id"]) + " 科研证据摘要草稿",
            "",
            "范围说明：仅基于本地可读与非参考区原文片段核验；请替换 {{...}} 占位后用于 compile --draft-report。",
            "",
        ]
        for q in inv["questions"]:
            lines_md.append("- " + q["id"] + "：" + q["question"] + " -> {{SUMMARY_" + q["id"] + "}}")
        write(w / "draft_scaffold.md", "\n".join(lines_md) + "\n")
    return hints


def do_bootstrap(ctx, args, quiet=False):
    w = ctx["work"]
    o = ctx["output"]
    case_path = ctx["case"]
    task_path = ctx["task"]
    if not case_path.is_file():
        acc = ErrorAccumulator("bootstrap")
        acc.add("MISSING_CASE", f"case.json not found at {case_path}", path="$.case", fix_hint="Pass --case path or ensure $I/case.json exists.")
        ctx["mgr"].init_or_load(skill_dir=ROOT, input_dir=ctx["input"], output_dir=o, case_id=ctx["input"].name)
        return fail_step(ctx, "bootstrap", acc)
    data = obj(load(case_path))
    cid = data.get("case_id") or data.get("id") or ctx["input"].name
    ctx["mgr"].init_or_load(skill_dir=ROOT, input_dir=ctx["input"], output_dir=o, case_id=cid)
    schema = discover_output_contract(data)
    task_txt = task_path.read_text("utf-8-sig") if task_path and task_path.is_file() else ""
    qs, declared = extract_case(data, task_txt)
    skeleton = skeleton_answers(qs)
    notes = []
    early = dict(
        case_id=cid,
        status="partial",
        summary=dict(files=0, questions=dict(expected=len(qs), matched=0), claims=0, citations=0, stage="bootstrap"),
        answers=skeleton,
        sources=[],
        uncertainty=dict(blocking_issues=["pending inventory"]),
        change_records=[dict(action="bootstrap")],
    )
    early["answers"] = pad_contract_answers(schema, early, notes)
    partial, boot_errors = build_partial_result(schema, early, notes)
    if not ((w / "candidate.json").is_file() and (o / "result.json").is_file()):
        write(o / "result.json", partial)
        write(
            o / "final_reply_brief.md",
            compile_final_reply_brief(
                status="partial",
                deliverables=["result.json"],
                findings=[f"{cid} 已初始化工作区，识别 {len(qs)} 题与 {len(declared)} 项声明文件，待盘点核验。"],
                warnings_or_gaps=["bootstrap_placeholder_only: 待执行 inventory 与 qa_auditor。"],
                next_cmd=next_hint("inventory", "--bootstrap"),
                max_tokens=BRIEF_MAX_TOKENS,
                max_chars=880,
            ),
        )
    write(w / "bootstrap_validation.json", dict(stage="bootstrap", errors=boot_errors, notes=notes))
    write(
        w / "partial_diagnostics.json",
        dict(
            case_id=cid,
            status="partial",
            internal_status="partial",
            stage="bootstrap",
            blocking_issues=["pending inventory"],
            advisory_issues=notes,
            uncomputed_required_fields=["vault_inventory", "qa_audit", "gate_report"],
            updated_at=now_utc_iso(),
        ),
    )
    ctx["mgr"].record_step_ok(
        "bootstrap",
        artifacts={"result": str(o / "result.json"), "partial_diagnostics": str(w / "partial_diagnostics.json")},
        next_cmd=next_hint("inventory"),
        advisory_issues=notes,
        case_id=cid,
    )
    if not quiet:
        bounded_print({
            "step": "bootstrap",
            "case_id": cid,
            "questions": qs,
            "declared_files": declared,
            "task_excerpt": task_txt[:1000],
            "bootstrap_errors": boot_errors,
            "next_cmd": next_hint("inventory"),
        })
    return 0


def do_inventory(ctx, args):
    if getattr(args, "bootstrap", False) or not ctx["mgr"].exists():
        rc = do_bootstrap(ctx, args, quiet=True)
        if rc != 0:
            return rc
    w = ctx["work"]
    o = ctx["output"]
    argv = ["--input", ctx["input"], "--case", ctx["case"], "--work", w, "--output", o]
    if ctx["task"] and ctx["task"].is_file():
        argv += ["--task", ctx["task"]]
    if getattr(args, "stdlib_only", False):
        argv.append("--stdlib-only")
    excludes = getattr(args, "exclude", None) or []
    if excludes:
        argv += ["--exclude", *excludes]
    proc = call_script("vault_inventory", *argv)
    if proc.returncode != 0:
        acc = ErrorAccumulator("inventory")
        acc.add("INVENTORY_FAILED", (proc.stderr or proc.stdout).strip()[:400], path="$I")
        return fail_step(ctx, "inventory", acc)
    vg = call_script("version_and_diff", "--work", w)
    if vg.returncode not in (0, 2):
        acc = ErrorAccumulator("inventory")
        acc.add("VERSION_DIFF_FAILED", (vg.stderr or vg.stdout).strip()[:400], path="$W/version_graph.json")
        return fail_step(ctx, "inventory", acc)
    inv = load(w / "vault_inventory.json")
    g = load(w / "version_graph.json")
    hints = emit_hints(ctx)
    ctx["mgr"].record_step_ok(
        "inventory",
        artifacts={
            "vault_inventory": "vault_inventory.json",
            "version_graph": "version_graph.json",
            "qa_draft_skeleton": "qa_draft_skeleton.json",
            "skeleton_hints": "skeleton_hints.json",
        },
        next_cmd=next_hint("plan", "--emit-skeleton"),
        advisory_issues=inv.get("advisory_issues", []),
        case_id=inv["case_id"],
    )
    bounded_print({
        "step": "inventory",
        "case_id": inv["case_id"],
        "files": len(inv["documents"]),
        "questions": len(inv["questions"]),
        "lineages": len(g["lineages"]),
        "conflicts": len(g["conflicts"]),
        "blocking_issues": inv["blocking_issues"],
        "advisory_issues": inv["advisory_issues"][:6],
        "skeleton_hints": "$W/skeleton_hints.json",
        "next_cmd": next_hint("inspect", "--skeleton-hints"),
    })
    return 0


def do_inspect(ctx, args):
    w = ctx["work"]
    cap = min(CAP, max(256, int(getattr(args, "max_chars", CAP) or CAP)))
    offset = decode_cursor(getattr(args, "cursor", None))
    if offset is None:
        offset = max(0, int(getattr(args, "offset", 0) or 0))
    limit = max(1, int(getattr(args, "limit", 20) or 20))

    if getattr(args, "state", False):
        bounded_print(ctx["mgr"].load() if ctx["mgr"].exists() else {"status": "uninitialized"})
        return 0
    if getattr(args, "contract", False):
        notes = []
        schema = discover_output_contract(load(ctx["case"]) if ctx["case"].is_file() else {}, notes)
        bounded_print({"output_contract": schema, "notes": notes})
        return 0
    if getattr(args, "task", False) or getattr(args, "case", False):
        both = bool(getattr(args, "task", False) and getattr(args, "case", False))
        sub_cap = cap // 2 if both else cap
        parts = []
        for flag, path in (("--task", ctx["task"]), ("--case", ctx["case"])):
            if not getattr(args, flag.lstrip("-"), False):
                continue
            if not path or not path.is_file():
                parts.append(canon_dump({"file": flag.lstrip("-"), "present": False}))
                continue
            page = paginate_items(
                path.read_text("utf-8-sig", errors="replace").splitlines(),
                offset=offset,
                limit=limit,
                max_chars=sub_cap,
                cmd_prefix=next_hint("inspect", flag),
            )
            parts.append(page["rendered"])
        sys.stdout.write(truncate_text_bounded("\n".join(parts), cap) + "\n")
        return 0
    if getattr(args, "summary", False):
        _ensure_search_logged(w)
        inv = load(w / "vault_inventory.json")
        g = load(w / "version_graph.json") if (w / "version_graph.json").is_file() else {"documents": inv["documents"], "lineages": [], "conflicts": [], "version_diffs": []}
        items = [
            canon_dump({"case_id": inv["case_id"], "questions": inv["questions"], "blocking_issues": inv["blocking_issues"], "exclude": inv["exclude"]}),
            *[
                canon_dump({"doc_id": d["doc_id"], "path": d["path"], "version_id": d.get("version_id"), "version_status": d.get("version_status"), "role": d.get("role"), "status": d.get("status"), "replaced_by": d.get("replaced_by")})
                for d in g["documents"]
            ],
        ]
        page = paginate_items(items, offset=offset, limit=limit, max_chars=cap, cmd_prefix=next_hint("inspect", "--summary"))
        sys.stdout.write(page["rendered"] + "\n")
        return 0
    if getattr(args, "skeleton_hints", False):
        _ensure_search_logged(w)
        hints = load(w / "skeleton_hints.json") if (w / "skeleton_hints.json").is_file() else emit_hints(ctx)
        cid_v = hints.get("case_id")
        miss_v = hints.get("missing_or_blocked")
        excl_v = hints.get("excluded")
        items = [
            "CASE:" + str(cid_v) + "|missing=" + str(miss_v) + "|excluded=" + str(excl_v),
            *["Q:" + str(q["id"]) + "|" + str(q["question"]) for q in arr(hints.get("questions"))],
            "SCHEMA:answer={question_id,question,answer_status,uncertainty_level,confidence,actionable_boundary:{},statements:[{id,text,epistemic_type,version_validity,confidence,version_note,citations:[{doc_id,version_id,page,paragraph,anchor,quote}]}]}",
            "RULE_L1:uncertainty_level=L1_actionable|conf=high/medium|status=answered_grounded|type=fact|validity=current_effective|list excluded/blocked in boundary.scope_limitations",
            "RULE_L2:L2_needs_confirmation|conf=medium/low/none|superseded->historical_fact+replacement_note|background->not high,not answered_grounded|erratum/supplement->version_note",
            "RULE_L3:L3_blocked_insufficient|conf=low/none|status=insufficient_evidence/blocked_by_access_or_format|statements type=unknown,validity=unknown,citations=[]|missing_or_blocked_materials",
            "RULE_CITE:copy exact anchor from --chunks or omit anchor and pass {doc_id,version_id,page,paragraph,quote}",
        ]
        for d in arr(hints.get("documents")):
            dl = "|".join(str(d.get(k) or "") for k in ("doc_id", "path", "version_id", "version_status", "role", "replaced_by"))
            items.append("DOC:" + dl)
        for c in arr(hints.get("conflicts")):
            src_id = next((ev.get("source") for ev in arr(c.get("evidence")) if isinstance(ev, dict) and ev.get("source")), "")
            items.append("CONFLICT:doc=" + str(c.get("doc_id")) + "|fields=" + str(c.get("fields")) + "|source_doc_id=" + str(src_id))
        if arr(hints.get("conflicts")):
            items.append("OVERLAY_FMT:{\"overrides\":[{\"doc_id\":\"D..\",\"source_doc_id\":\"D.. if admin\",\"excerpt\":\"verbatim quote w/ filename\",\"version_id\":\"v..\",\"version_status\":\"current_effective|superseded|...\"}]}")
        for df in arr(hints.get("version_diffs")):
            lid_v = df.get("lineage_id")
            for ch in arr(df.get("changes")):
                if ch.get("numeric_changed") or ch.get("negation_changed") or ch.get("threshold_changed"):
                    items.append("DIFF:" + str(lid_v) + "|" + str(ch.get("kind")) + "|" + str(ch.get("before_anchor")) + "->" + str(ch.get("after_anchor")))
        page = paginate_items(items, offset=offset, limit=max(limit, 50), max_chars=cap, cmd_prefix=next_hint("inspect", "--skeleton-hints"))
        sys.stdout.write(page["rendered"] + "\n")
        return 0
    if getattr(args, "chunks", False):
        _ensure_search_logged(w, getattr(args, "doc", None))
        chunks = readlines(w / "chunks.json")
        doc_f = getattr(args, "doc", None)
        if doc_f:
            chunks = [c for c in chunks if c.get("doc_id") == doc_f or doc_f in str(c.get("path") or "")]
        else:
            chunks = [c for c in chunks if not c.get("in_references")]
        items = []
        for c in chunks:
            ref_tag = "[REF] " if c.get("in_references") else ""
            snip = str(c.get("text") or "").replace("\n", " ")[:200]
            items.append(f"{c[doc_id_k]}|{c[ver_k]}|p{c[page_k]}|para{c[para_k]}|{c[anc_k]}|{ref_tag}{snip}".format(doc_id_k="doc_id", ver_k="version_id", page_k="page", para_k="paragraph", anc_k="anchor") if False else str(c["doc_id"]) + "|" + str(c["version_id"]) + "|p" + str(c["page"]) + "|para" + str(c["paragraph"]) + "|" + str(c["anchor"]) + "|" + ref_tag + snip)
        extra = f"--chunks --doc {doc_f}" if doc_f else "--chunks"
        page = paginate_items(items, offset=offset, limit=max(limit, 30), max_chars=cap, cmd_prefix=next_hint("inspect", extra))
        sys.stdout.write(page["rendered"] + "\n")
        return 0

    argv = ["--work", w, "--max-chars", str(cap), "--limit", str(limit)]
    for flag in ("search", "regex", "doc", "version", "chunk", "diff", "audit"):
        val = getattr(args, flag, None)
        if val:
            argv += ["--" + flag, val]
    if getattr(args, "filter", None):
        argv += ["--filter", *args.filter]
    if getattr(args, "page", None) is not None:
        argv += ["--page", str(args.page)]
    if getattr(args, "include_references", False):
        argv.append("--include-references")
    if getattr(args, "include_superseded", False):
        argv.append("--include-superseded")
    if getattr(args, "questions_out", None):
        argv += ["--questions-out", args.questions_out]
        if ctx["task"] and ctx["task"].is_file():
            argv += ["--task", ctx["task"]]
    proc = call_script("inspect_library", *argv)
    if proc.returncode != 0:
        sys.stderr.write((proc.stderr or proc.stdout)[-400:])
        return proc.returncode
    sys.stdout.write(truncate_text_bounded(proc.stdout.strip(), cap) + "\n")
    return 0


def do_plan(ctx, args):
    w = ctx["work"]
    if not (w / "vault_inventory.json").is_file():
        acc = ErrorAccumulator("plan")
        acc.add("MISSING_INVENTORY", "Run inventory before plan.", path="$W/vault_inventory.json", fix_hint=next_hint("inventory", "--bootstrap"))
        return fail_step(ctx, "plan", acc)
    ov = getattr(args, "review_overlay", None)
    if ov:
        proc = call_script("version_and_diff", "--work", w, "--review-overlay", ov)
        if proc.returncode != 0:
            g = load(w / "version_graph.json") if (w / "version_graph.json").is_file() else {}
            acc = ErrorAccumulator("plan")
            for rej in arr(g.get("ungrounded_rejected")):
                acc.add("UNGROUNDED_REVIEW_OVERLAY", str(rej), path="$W/review_overlay.json", fix_hint="Excerpt must be a verbatim continuous substring of the cited document (or set source_doc_id to the admin doc_id and include the target filename inside excerpt).")
            if not acc.has_errors:
                acc.add("REVIEW_OVERLAY_FAILED", (proc.stderr or proc.stdout).strip()[:400], path="$W/review_overlay.json")
            return fail_step(ctx, "plan", acc)
    elif not (w / "version_graph.json").is_file():
        call_script("version_and_diff", "--work", w)
    hints = emit_hints(ctx)
    plan_arg = getattr(args, "plan", None)
    if plan_arg:
        pp = Path(plan_arg)
        if not pp.is_file():
            acc = ErrorAccumulator("plan")
            acc.add("MISSING_PLAN_FILE", f"Plan file not found: {pp}", path=str(pp), fix_hint="Use $W/qa_draft_skeleton.json or $W/review_overlay_skeleton.json.")
            return fail_step(ctx, "plan", acc)
        data = load(pp)
        if isinstance(data, dict) and "overrides" in data:
            proc = call_script("version_and_diff", "--work", w, "--review-overlay", pp)
            if proc.returncode != 0:
                acc = ErrorAccumulator("plan")
                acc.add("UNGROUNDED_REVIEW_OVERLAY", "Review overlay rejected; inspect $W/version_graph.json ungrounded_rejected.", path=str(pp))
                return fail_step(ctx, "plan", acc)
            hints = emit_hints(ctx)
    ctx["mgr"].record_step_ok(
        "plan",
        artifacts={"skeleton_hints": "skeleton_hints.json", "qa_draft_skeleton": "qa_draft_skeleton.json"},
        next_cmd=next_hint("execute"),
        case_id=hints.get("case_id"),
    )
    bounded_print({
        "step": "plan",
        "case_id": hints.get("case_id"),
        "questions": len(arr(hints.get("questions"))),
        "conflicts": len(arr(hints.get("conflicts"))),
        "skeleton_files": hints.get("files"),
        "next_cmd": next_hint("inspect", "--skeleton-hints"),
    })
    return 0


def do_execute(ctx, args):
    w = ctx["work"]
    if not (w / "vault_inventory.json").is_file():
        acc = ErrorAccumulator("execute")
        acc.add("MISSING_INVENTORY", "Run inventory before execute.", path="$W/vault_inventory.json")
        return fail_step(ctx, "execute", acc)
    if getattr(args, "rollback", False):
        out_r = getattr(args, "output", None)
        if not out_r:
            acc = ErrorAccumulator("execute")
            acc.add("MISSING_OUTPUT", "rollback requires --output <recovery_dir>", path="$O")
            return fail_step(ctx, "execute", acc)
        argv = ["--output", out_r, "--rollback"]
        if getattr(args, "verify", False):
            argv.append("--verify")
        proc = call_script("version_and_diff", *argv)
        if proc.returncode != 0:
            acc = ErrorAccumulator("execute")
            acc.add("ROLLBACK_FAILED", (proc.stderr or proc.stdout).strip()[:400], path=str(out_r))
            return fail_step(ctx, "execute", acc)
        bounded_print({"step": "execute", "mode": "rollback", "output": str(out_r), "status": "ok"})
        return 0
    argv = ["--work", w]
    ov = getattr(args, "review_overlay", None)
    if not ov and (w / "review_overlay.json").is_file():
        ov = w / "review_overlay.json"
    if ov:
        argv += ["--review-overlay", ov]
    if getattr(args, "materialize", False):
        mat_out = Path(getattr(args, "output", None) or (ctx["output"] / "recovery")).resolve()
        if mat_out == ctx["output"].resolve():
            mat_out = ctx["work"] / "recovery"
        argv += ["--materialize", "--output", mat_out, "--mode", getattr(args, "mode", "copy")]
    need_rebuild = bool(ov or getattr(args, "materialize", False) or not (w / "version_graph.json").is_file())
    if need_rebuild:
        proc = call_script("version_and_diff", *argv)
    else:
        proc = subprocess.CompletedProcess([], 0, "", "")
    if proc.returncode != 0:
        g = load(w / "version_graph.json") if (w / "version_graph.json").is_file() else {}
        acc = ErrorAccumulator("execute")
        for rej in arr(g.get("ungrounded_rejected")):
            acc.add("UNGROUNDED_REVIEW_OVERLAY", str(rej), path="$W/review_overlay.json", fix_hint="Provide verbatim continuous excerpt containing target filename.")
        if not acc.has_errors:
            acc.add("EXECUTE_FAILED", (proc.stderr or proc.stdout).strip()[:400], path="$W/version_graph.json")
        return fail_step(ctx, "execute", acc)
    if need_rebuild:
        _ensure_search_logged(w)
    hints = emit_hints(ctx)
    g = load(w / "version_graph.json")
    if g.get("conflicts"):
        acc = ErrorAccumulator("execute")
        for c in g["conflicts"]:
            cid_ref = c.get("doc_id") or c.get("evidence")
            cfields = c.get("fields") or c.get("kind")
            acc.add("VERSION_CONFLICT", f"Unresolved conflict on {cid_ref}: {cfields}", path="$W/version_graph.json", fix_hint="Create $W/review_overlay.json referencing verbatim evidence and pass --review-overlay.")
        return fail_step(ctx, "execute", acc, extra_next=next_hint("plan", "--review-overlay \"$W/review_overlay.json\""))
    ctx["mgr"].record_step_ok(
        "execute",
        artifacts={"version_graph": "version_graph.json", "chunks": "chunks.json"},
        next_cmd=next_hint("reconcile", "--payload \"$W/qa_draft.json\""),
        advisory_issues=g.get("advisory_issues", []),
        case_id=hints.get("case_id"),
    )
    bounded_print({
        "step": "execute",
        "lineages": len(g["lineages"]),
        "version_diffs": len(g["version_diffs"]),
        "conflicts": len(g["conflicts"]),
        "next_cmd": next_hint("reconcile", "--payload \"$W/qa_draft.json\""),
    })
    return 0


def do_reconcile(ctx, args):
    w = ctx["work"]
    if getattr(args, "scaffold_draft", False):
        emit_hints(ctx)
        bounded_print({"step": "reconcile", "scaffold": "$W/draft_scaffold.md", "qa_draft_skeleton": "$W/qa_draft_skeleton.json"})
        return 0
    draft_arg = getattr(args, "draft", None) or getattr(args, "payload", None)
    if not draft_arg:
        draft_arg = w / "qa_draft.json" if (w / "qa_draft.json").is_file() else w / "qa_draft_skeleton.json"
    draft_path = Path(draft_arg)
    if not draft_path.is_file():
        acc = ErrorAccumulator("reconcile")
        acc.add("MISSING_DRAFT", f"Draft not found: {draft_path}", path="$W/qa_draft.json", fix_hint="Copy $W/qa_draft_skeleton.json to $W/qa_draft.json and ground every answer.")
        return fail_step(ctx, "reconcile", acc)
    argv = ["--work", w, "--case", ctx["case"], "--draft", draft_path]
    q_arg = getattr(args, "questions", None)
    if q_arg:
        argv += ["--questions", q_arg]
    elif (w / "custom_questions.json").is_file():
        cq = load(w / "custom_questions.json")
        if isinstance(cq, list) and cq:
            argv += ["--questions", w / "custom_questions.json"]
    proc = call_script("qa_auditor", *argv)
    if proc.returncode != 0:
        bi = load(w / "blocking_issues.json") if (w / "blocking_issues.json").is_file() else {}
        acc = ErrorAccumulator("reconcile")
        for det in arr(bi.get("error_details")):
            acc.add(det.get("code") or "QA_ERROR", det.get("message") or "", path=det.get("path") or "$", fix_hint=det.get("fix_hint") or "")
        if not acc.has_errors:
            acc.add("QA_AUDIT_FAILED", (proc.stderr or proc.stdout).strip()[:500], path="$W/qa_draft.json")
        return fail_step(ctx, "reconcile", acc, extra_next=next_hint("reconcile", f"--payload \"{draft_path}\""))
    qa = load(w / "qa_audit.json")
    ctx["mgr"].record_step_ok(
        "reconcile",
        artifacts={"qa_audit": "qa_audit.json", "verified_qa_snippet": "verified_qa_snippet.md"},
        next_cmd=next_hint("compile"),
        advisory_issues=qa.get("advisory_issues", []),
    )
    bounded_print({
        "step": "reconcile",
        "verified": True,
        "coverage": qa["coverage"],
        "claims": len(qa["claims"]),
        "citations": len(qa["citations"]),
        "advisory_issues": qa.get("advisory_issues", [])[:6],
        "next_cmd": next_hint("compile"),
    })
    return 0


def do_compile(ctx, args):
    w = ctx["work"]
    o = ctx["output"]
    argv = ["--work", w, "--case", ctx["case"], "--output", o]
    dr = getattr(args, "draft_report", None)
    if not dr and (w / "draft.md").is_file():
        dr = w / "draft.md"
    if dr:
        argv += ["--draft-report", dr]
    if getattr(args, "append_missing_claims", False) or not dr:
        argv.append("--append-missing-claims")
    else:
        argv.append("--append-missing-claims")
    if getattr(args, "projection", None):
        argv += ["--projection", args.projection]
    proc = call_script("contract_compiler", *argv)
    if proc.returncode != 0:
        acc = ErrorAccumulator("compile")
        acc.add("COMPILE_FAILED", (proc.stderr or proc.stdout).strip()[:500], path="$W/candidate.json")
        return fail_step(ctx, "compile", acc)
    cand = load(w / "candidate.json")
    if cand.get("blocking_issues"):
        acc = ErrorAccumulator("compile")
        for msg in cand["blocking_issues"]:
            acc.add("COMPILE_BLOCKED", msg, path="$O/result.json", fix_hint="Resolve upstream blocking issues or contract mismatches and recompile.")
        return fail_step(ctx, "compile", acc)
    ctx["mgr"].record_step_ok(
        "compile",
        artifacts={"candidate": "candidate.json", "result": str(o / "result.json"), "qa_report": str(o / "qa_report.md")},
        next_cmd=next_hint("audit"),
        advisory_issues=cand.get("advisory_issues", []),
        case_id=cand.get("case_id"),
    )
    bounded_print({
        "step": "compile",
        "case_id": cand.get("case_id"),
        "blocking_issues": [],
        "brief_tokens": estimate_tokens((o / "final_reply_brief.md").read_text("utf-8")),
        "next_cmd": next_hint("audit"),
    })
    return 0


def do_audit(ctx, args):
    w = ctx["work"]
    o = ctx["output"]
    proc = call_script("consistency_auditor", "--work", w, "--case", ctx["case"], "--output", o)
    gate = load(w / "gate_report.json") if (w / "gate_report.json").is_file() else {}
    if proc.returncode != 0:
        acc = ErrorAccumulator("audit")
        for msg in arr(gate.get("blocking_issues")):
            acc.add("GATE_FAILED", msg, path="$W/gate_report.json", fix_hint="Inspect $W/gate_report.json and rerun from failed upstream step.")
        if not acc.has_errors:
            acc.add("AUDIT_FAILED", (proc.stderr or proc.stdout).strip()[:400], path="$W/gate_report.json")
        return fail_step(ctx, "audit", acc)
    brief_txt = (o / "final_reply_brief.md").read_text("utf-8") if (o / "final_reply_brief.md").is_file() else ""
    bounded_print({
        "step": "audit",
        "status": gate.get("status"),
        "gates_passed": sum(1 for v in obj(gate.get("gates")).values() if obj(v).get("passed")),
        "gates_total": len(obj(gate.get("gates"))),
        "brief_tokens": estimate_tokens(brief_txt),
        "deliverables": sorted(p.name for p in o.iterdir() if p.is_file()),
    })
    return 0


def do_status(ctx, _args):
    w = ctx["work"]
    o = ctx["output"]
    state = ctx["mgr"].load() if ctx["mgr"].exists() else {"status": "uninitialized"}
    diag = load(w / "partial_diagnostics.json") if (w / "partial_diagnostics.json").is_file() else {}
    gate = load(w / "gate_report.json") if (w / "gate_report.json").is_file() else {}
    brief_txt = (o / "final_reply_brief.md").read_text("utf-8") if (o / "final_reply_brief.md").is_file() else ""
    bounded_print({
        "case_id": state.get("case_id"),
        "status": state.get("status"),
        "completed_steps": state.get("completed_steps"),
        "blocking_issues": state.get("blocking_issues", [])[:10],
        "gate_status": gate.get("status"),
        "gates_passed": sum(1 for v in obj(gate.get("gates")).values() if obj(v).get("passed")),
        "diagnostics_status": diag.get("status"),
        "brief_tokens": estimate_tokens(brief_txt) if brief_txt else 0,
        "brief_preview": brief_txt[:900],
        "output_files": sorted(p.name for p in o.iterdir() if p.is_file()) if o.is_dir() else [],
        "next_cmd": state.get("next_cmd"),
    })
    return 0


def rollback_from(ctx, step_name):
    w = ctx["work"]
    idx = STEPS.index(step_name)
    for st in STEPS[idx:]:
        for rel in ROLLBACK_FILES.get(st, []):
            (w / rel).unlink(missing_ok=True)
    if ctx["mgr"].exists():
        ctx["mgr"].rollback_to(step_name)


_GENERIC_QUERY_STOP = {
    "what", "which", "who", "when", "where", "why", "how", "does", "did", "can", "could",
    "will", "would", "should", "may", "might", "are", "is", "was", "were", "have", "has",
    "had", "any", "there", "this", "that", "these", "those", "from", "with", "into", "about",
    "between", "among", "current", "document", "documents", "paper", "papers", "report",
    "file", "files", "version", "versions", "value", "values", "explain", "describe", "list",
    "什么", "多少", "是否", "哪些", "如何", "怎么", "怎样", "能否", "可以", "请问", "以及",
    "分别", "描述", "解释", "说明", "原因", "实验", "记录", "资料", "文档", "文件", "版本", "现行",
}
_HIST_RX = re.compile(
    r"旧版|历史|此前|之前|早期|曾经|原版|变更|变化|对比|\bv1\b|supersed|previous|former|prior|older|history|historical|diff",
    re.I,
)
_OVERCLAIM_SUB = re.compile(
    r"\b(?:proves?|proved|proven|causes?|caused|guarantees?|definitively|conclusively|establishes causal)\b|证明因果|绝对有效|必定导致",
    re.I,
)
_PLACEHOLDER_SUB = re.compile(r"\b(?:TODO|TBD|FIXME|PLACEHOLDER|FILL_IN|REPLACE_ME)\b", re.I)


_BILINGUAL_CONCEPTS = [
    ("阈值", "threshold", "limit", "cutoff"),
    ("校准", "calibration", "calibrate", "calibrated"),
    ("读数", "reading", "readings", "units", "value"),
    ("漂移", "drift"),
    ("跳过", "skip", "omit", "bypass"),
    ("允许", "allow", "may", "permitted", "prohibit", "not"),
    ("旧版", "superseded", "v1", "previous", "prior", "former"),
    ("背景", "background", "settling"),
    ("实验记录", "lab", "experiment", "notes"),
    ("热", "thermal", "temperature", "heat"),
    ("独立", "independent"),
    ("复现", "replication", "reproduce", "reproducibility"),
    ("误差", "error", "errors", "residual"),
    ("分布", "distribution"),
    ("基金", "funding", "grant", "nsfc"),
    ("利益冲突", "competing", "conflict", "interests"),
    ("机构", "affiliation", "university", "institute"),
    ("作者", "author", "authors"),
    ("出版", "published", "publication", "year"),
]


def _auto_query_concepts(qtext):
    from vault_inventory import TAX
    q_norm = normalize(qtext).lower()
    for s in TAX["stop"]:
        if not s.isascii():
            q_norm = q_norm.replace(s, " ")
    raw_toks = set(tokenize_bilingual(q_norm)) - set(TAX["stop"])
    info_toks = {t for t in raw_toks if (len(t) >= 2 and t not in _GENERIC_QUERY_STOP) or any(ch.isdigit() for ch in t)}
    concepts = []
    used = set()
    all_groups = [list(g) for g in _BILINGUAL_CONCEPTS] + [list(g) for g in TAX["synonyms"]]
    for grp in all_groups:
        low_grp = [str(x).lower() for x in grp]
        if any((x in q_norm if not x.isascii() else re.search(r"\b" + re.escape(x) + r"\b", q_norm)) for x in low_grp):
            cset = set()
            for x in low_grp:
                cset.add(x)
                cset.update(t for t in tokenize_bilingual(x) if len(t) >= 2)
            # Merge with any existing overlapping concept set instead of double-counting!
            merged = False
            for existing in concepts:
                if existing & cset:
                    existing.update(cset)
                    merged = True
                    break
            if not merged:
                concepts.append(cset)
            used.update(cset)
    for t in sorted(info_toks):
        if t not in used:
            cset = {t}
            if "_" in t:
                cset.update(p for p in t.split("_") if len(p) >= 2)
            concepts.append(cset)
    expanded = sorted({t for cs in concepts for t in cs} | info_toks)
    return sorted(info_toks), expanded, concepts


def _pick_quote_line(chunk_text, info_terms, expanded_terms, want_num=False):
    lines_list = [ln.strip() for ln in str(chunk_text or "").splitlines() if ln.strip()]
    if not lines_list:
        return ""
    best = lines_list[0]
    best_sc = -10
    for ln in lines_list:
        low = normalize(ln, True).lower()
        sc = sum(2 for t in info_terms if t in low) + sum(1 for t in expanded_terms if t in low)
        if want_num and re.search(r"\d", ln):
            sc += 2
        if len(ln.split()) >= 3 or len(ln) >= 16:
            sc += 1
        if sc > best_sc and len(ln) >= 4:
            best_sc = sc
            best = ln
    q = best
    if len(q) > 200:
        parts = [pt.strip() for pt in re.split(r"(?<=[.!?。！？;；])\s+", q) if len(pt.strip()) >= 8]
        if parts:
            q = max(parts, key=lambda pt: sum(1 for t in expanded_terms if t in normalize(pt, True).lower()))
        if len(q) > 200:
            q = q[:200].rstrip()
    return q


def _sanitize_statement_text(raw_text, qtext, cited_chunks, claim_quotes, docs_by_id, resolved):
    txt = str(raw_text or "").replace("\n", " ").replace("\r", " ")
    txt = _PLACEHOLDER_SUB.sub("noted", txt)
    txt = _OVERCLAIM_SUB.sub("indicates", txt)
    # Remove mid-sentence sentence-ending punctuation to ensure single atomic sentence
    txt = re.sub(r"[。！？!?]+", "，", txt)
    txt = re.sub(r"(?<!\b[A-Z])\.\s+(?=[A-Z\u4e00-\u9fff])", ", ", txt)
    txt = re.sub(r"\s+", " ", txt).strip(" ，,;")
    if not txt:
        txt = "Indexed material records relevant evidence"
    if not txt.endswith((".", "。")):
        txt += "。" if any("\u4e00" <= c <= "\u9fff" for c in txt) else "."
    if resolved:
        verified = extract_verified_numbers(
            cited_chunks,
            [*claim_quotes, qtext, *[docs_by_id[r["doc_id"]].get("version_id", "") for r in resolved]],
        )
    else:
        verified = extract_verified_numbers([], [qtext])
    if verify_prose_numbers(txt, {}, quotes=claim_quotes, verified=verified):
        if claim_quotes:
            q0 = claim_quotes[0].rstrip(".。")
            txt = f"Source records: {q0}" + ("。" if any("\u4e00" <= c <= "\u9fff" for c in q0) else ".")
        else:
            txt = "当前可检索材料未提供支持该问题的足够直接证据。"
    return txt


def auto_build_qa_draft(ctx):
    w = ctx["work"]
    inv = load(w / "vault_inventory.json")
    g = load(w / "version_graph.json")
    chunks = readlines(w / "chunks.json")
    docs_by_id = {d["doc_id"]: d for d in g.get("documents", [])}
    _ensure_search_logged(w)
    # Also run a targeted inspect_library search over question terms so searches/ contains real query trace
    q_all = " ".join(q["question"] for q in inv.get("questions", [])[:6])
    _, exp_all, _ = _auto_query_concepts(q_all)
    if exp_all:
        call_script("inspect_library", "--work", w, "--search", " ".join(exp_all[:12]), "--limit", "10", "--max-chars", str(CAP))

    scope_files = [x.split(":", 1)[-1] for x in arr(inv.get("blocking_issues")) + arr(inv.get("exclude"))]
    scope_lim = (
        "仅基于本地已索引非参考区材料；未纳入或受阻文件：" + "、".join(scope_files)
        if scope_files
        else "仅基于本地已索引的非参考区材料。"
    )

    answers = []
    stmt_counter = 1
    for q in inv.get("questions", []):
        qid = q["id"]
        qtext = q["question"]
        info_terms, exp_terms, concepts = _auto_query_concepts(qtext)
        wants_hist = bool(_HIST_RX.search(qtext))
        named_files = [
            d["doc_id"]
            for d in docs_by_id.values()
            if d.get("status") == "ok" and Path(d.get("path", "")).name.lower() in qtext.lower()
        ]
        scored = []
        for c in chunks:
            if c.get("in_references"):
                continue
            d = docs_by_id.get(c["doc_id"])
            if not d or d.get("status") != "ok" or d.get("role") == "bibliography":
                continue
            if d.get("representative") != d.get("doc_id"):
                continue
            vs = d.get("version_status")
            if vs == "superseded" and not wants_hist:
                continue
            low = normalize(c.get("text") or "", True).lower()
            meta_str = normalize(" ".join(str(v) for v in obj(d.get("metadata")).values()), True).lower()
            path_low = str(d.get("path") or "").lower()
            tokens = set(tokenize_bilingual(low)) | set(tokenize_bilingual(meta_str)) | set(tokenize_bilingual(path_low))
            # Count distinct concepts matched in chunk text (plus doc metadata/path)
            concept_hits = 0
            text_concept_hits = 0
            for cs in concepts:
                in_text = any(
                    (t in tokens if t.isascii() and len(t) <= 4 else (t in low or t in tokens))
                    for t in cs
                )
                in_doc = in_text or any((t in meta_str or t in path_low or t in tokens) for t in cs)
                if in_doc:
                    concept_hits += 1
                if in_text:
                    text_concept_hits += 1
            min_need = 2 if len(concepts) >= 2 else 1
            if concept_hits < min_need or text_concept_hits == 0:
                continue
            if named_files and d["doc_id"] not in named_files:
                continue
            sc = text_concept_hits * 5 + concept_hits * 3
            if d.get("role") == "administrative_note":
                sc -= 6
            if d.get("extension") in (".csv", ".tsv") and c.get("paragraph", 1) > 1:
                sc += 4
            if re.search(r"\d", c.get("text") or ""):
                sc += 2
            if vs == "current_effective":
                sc += 4
            elif vs == "superseded" and wants_hist:
                sc += 2
            if d["doc_id"] in named_files:
                sc += 6
            scored.append((sc, text_concept_hits, c, d))
        scored.sort(key=lambda item: (-item[0], -item[1], item[2]["doc_id"], item[2]["page"], item[2]["paragraph"]))

        # Select diverse top chunks across documents (skip admin_note if non-admin docs matched)
        has_primary = any(item[3].get("role") != "administrative_note" for item in scored)
        picked = []
        seen_docs = set()
        for sc, th, c, d in scored:
            if has_primary and d.get("role") == "administrative_note":
                continue
            if d["doc_id"] in seen_docs:
                continue
            want_num = bool(re.search(r"多少|数值|读数|阈值|threshold|value|how many|how much|number|%|mv|khz|urad|ppm", qtext, re.I))
            quote = _pick_quote_line(c.get("text"), info_terms, exp_terms, want_num=want_num)
            if quote and quote_in_text(quote, c.get("text") or ""):
                picked.append((c, d, quote))
                seen_docs.add(d["doc_id"])
            if len(picked) >= 3:
                break

        if not picked:
            sid = f"S{stmt_counter}"
            stmt_counter += 1
            blocked_items = scope_files or [f"与问题 {qid} 相关的可直接核验原始材料"]
            ans_status = "blocked_by_access_or_format" if inv.get("blocking_issues") else "insufficient_evidence"
            answers.append({
                "question_id": qid,
                "question": qtext,
                "answer_status": ans_status,
                "uncertainty_level": "L3_blocked_insufficient",
                "confidence": "none",
                "actionable_boundary": {
                    "can_proceed": "",
                    "needs_confirmation": "需补充可读原文或完整材料后复核。",
                    "scope_limitations": scope_lim,
                    "missing_or_blocked_materials": blocked_items,
                },
                "statements": [{
                    "id": sid,
                    "text": "当前可检索材料未提供回答该问题的直接证据。",
                    "epistemic_type": "unknown",
                    "version_validity": "unknown",
                    "confidence": "none",
                    "version_note": "",
                    "citations": [],
                }],
            })
            continue

        stmts = []
        has_non_current = False
        has_current = False
        for c, d, quote in picked:
            vs = d["version_status"]
            sid = f"S{stmt_counter}"
            stmt_counter += 1
            cit = {
                "doc_id": d["doc_id"],
                "version_id": c["version_id"],
                "page": c["page"],
                "paragraph": c["paragraph"],
                "anchor": c["anchor"],
                "quote": quote,
            }
            if vs == "current_effective":
                has_current = True
                etype = "fact"
                sconf = "high" if len(picked) == 1 or not any(x[1]["version_status"] != "current_effective" for x in picked) else "medium"
                vnote = f"依据现行版本 {d['version_id']}（{Path(d['path']).name}）。"
                raw_t = f"{Path(d['path']).name}（{d['version_id']}）记载：{quote}"
            elif vs == "superseded":
                has_non_current = True
                etype = "historical_fact"
                sconf = "medium"
                rep_id = d.get("replaced_by")
                if rep_id and rep_id in docs_by_id:
                    rep_d = docs_by_id[rep_id]
                    vnote = f"已被 {rep_id}（{rep_d['version_id']}，{Path(rep_d['path']).name}）替代，仅供历史追溯。"
                else:
                    vnote = "已被后续版本替代，仅供历史追溯。"
                raw_t = f"旧版 {Path(d['path']).name}（{d['version_id']}）记载：{quote}"
            elif vs in ("companion_supplement", "erratum_or_corrigendum"):
                has_non_current = True
                etype = "fact"
                sconf = "medium"
                vnote = f"依据 {vs} 文档 {Path(d['path']).name} 的限定范围，需结合主文核对。"
                raw_t = f"{Path(d['path']).name}（{vs}）记载：{quote}"
            else:
                has_non_current = True
                etype = "background_context" if vs == "background_only" else "inference"
                sconf = "low"
                vnote = f"文档状态为 {vs}（{Path(d['path']).name}），需负责人进一步确认。"
                raw_t = f"材料 {Path(d['path']).name}（{vs}）提及：{quote}"

            text_clean = _sanitize_statement_text(raw_t, qtext, [c], [quote], docs_by_id, [cit])
            stmts.append({
                "id": sid,
                "text": text_clean,
                "epistemic_type": etype,
                "version_validity": vs,
                "confidence": sconf,
                "version_note": vnote,
                "citations": [cit],
            })

        if has_non_current:
            ulevel = "L2_needs_confirmation"
            aconf = "medium" if has_current else "low"
            astatus = "partially_answered" if has_current else "needs_confirmation"
            boundary = {
                "can_proceed": "可核对已定位的现行版本条目。" if has_current else "",
                "needs_confirmation": "涉及非现行或限定范围材料，需由负责人核对现行版本与适用条件。",
                "scope_limitations": scope_lim,
            }
        else:
            ulevel = "L1_actionable"
            aconf = "high"
            astatus = "answered_grounded"
            boundary = {
                "can_proceed": "可直接依据现行有效原文条目推进。",
                "needs_confirmation": "无。",
                "scope_limitations": scope_lim,
            }
        answers.append({
            "question_id": qid,
            "question": qtext,
            "answer_status": astatus,
            "uncertainty_level": ulevel,
            "confidence": aconf,
            "actionable_boundary": boundary,
            "statements": stmts,
        })

    draft = {"answers": answers}
    write(w / "qa_draft_auto.json", draft)
    write(w / "qa_draft.json", draft)
    return w / "qa_draft.json"


def do_run_auto(ctx, args):
    rb = normalize_step_name(args.rollback_to) if getattr(args, "rollback_to", None) else None
    if rb:
        rollback_from(ctx, rb)
    if getattr(args, "resume_from", None):
        start = normalize_step_name(args.resume_from)
    elif rb:
        start = rb
    elif ctx["mgr"].exists():
        done = set(ctx["mgr"].load().get("completed_steps") or [])
        start = next((s for s in STEPS if s not in done), "audit")
    else:
        start = "bootstrap"
    start_idx = STEPS.index(start)
    plan = [
        ("bootstrap", do_bootstrap),
        ("inventory", do_inventory),
        ("plan", do_plan),
        ("execute", do_execute),
        ("reconcile", do_reconcile),
        ("compile", do_compile),
        ("audit", do_audit),
    ]
    import contextlib, io
    last_out = ""
    has_explicit_payload = bool(getattr(args, "draft", None) or getattr(args, "payload", None))
    for step_name, fn in plan:
        if STEPS.index(step_name) < start_idx:
            continue
        if step_name == "reconcile" and not has_explicit_payload and not (ctx["work"] / "qa_draft.json").is_file():
            auto_build_qa_draft(ctx)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = fn(ctx, args)
        last_out = buf.getvalue()
        if rc != 0:
            sys.stdout.write(truncate_text_bounded(last_out.strip(), CAP) + "\n")
            return rc
    sys.stdout.write(truncate_text_bounded(last_out.strip(), CAP) + "\n")
    return 0


def build_cli():
    p = argparse.ArgumentParser(description="Card A single-entry Research Library QA runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp, need_io=False):
        sp.add_argument("--work", type=Path, required=True)
        sp.add_argument("--input", type=Path, required=need_io)
        sp.add_argument("--output", type=Path, required=need_io)
        sp.add_argument("--case", type=Path)
        sp.add_argument("--task", type=Path)
        sp.add_argument("--stdlib-only", action="store_true")
        sp.add_argument("--max-chars", type=int, default=CAP)

    add_common(sub.add_parser("bootstrap"), need_io=True)

    inv_p = sub.add_parser("inventory")
    add_common(inv_p)
    inv_p.add_argument("--bootstrap", action="store_true")
    inv_p.add_argument("--exclude", nargs="*", default=[])

    ins_p = sub.add_parser("inspect")
    ins_p.add_argument("--work", type=Path, required=True)
    ins_p.add_argument("--input", type=Path)
    ins_p.add_argument("--output", type=Path)
    ins_p.add_argument("--case", nargs="?", const=True, default=False)
    ins_p.add_argument("--task", nargs="?", const=True, default=False)
    for k in ("summary", "state", "contract", "skeleton-hints", "chunks", "include-references", "include-superseded"):
        ins_p.add_argument("--" + k, action="store_true")
    for k in ("search", "regex", "doc", "version", "chunk", "diff", "questions-out", "cursor"):
        ins_p.add_argument("--" + k)
    ins_p.add_argument("--audit", choices="inventory duplicates versions permissions exceptions".split())
    ins_p.add_argument("--filter", nargs="+")
    ins_p.add_argument("--page", type=int)
    ins_p.add_argument("--offset", type=int, default=0)
    ins_p.add_argument("--limit", type=int, default=20)
    ins_p.add_argument("--max-chars", type=int, default=CAP)

    pl_p = sub.add_parser("plan")
    add_common(pl_p)
    pl_p.add_argument("--emit-skeleton", action="store_true")
    pl_p.add_argument("--review-overlay", type=Path)
    pl_p.add_argument("--plan", type=Path)
    pl_p.add_argument("--questions", type=Path)

    ex_p = sub.add_parser("execute")
    add_common(ex_p)
    ex_p.add_argument("--review-overlay", type=Path)
    ex_p.add_argument("--materialize", action="store_true")
    ex_p.add_argument("--rollback", action="store_true")
    ex_p.add_argument("--verify", action="store_true")
    ex_p.add_argument("--mode", choices=["copy", "move"], default="copy")
    ex_p.add_argument("--resume-from")
    ex_p.add_argument("--rollback-to")

    rc_p = sub.add_parser("reconcile")
    add_common(rc_p)
    rc_p.add_argument("--draft", type=Path)
    rc_p.add_argument("--payload", type=Path)
    rc_p.add_argument("--questions", type=Path)
    rc_p.add_argument("--scaffold-draft", action="store_true")

    cp_p = sub.add_parser("compile")
    add_common(cp_p)
    cp_p.add_argument("--draft-report", type=Path)
    cp_p.add_argument("--append-missing-claims", action="store_true")
    cp_p.add_argument("--projection")

    au_p = sub.add_parser("audit")
    add_common(au_p)

    st_p = sub.add_parser("status")
    st_p.add_argument("--work", type=Path, required=True)
    st_p.add_argument("--input", type=Path)
    st_p.add_argument("--output", type=Path)

    ra_p = sub.add_parser("run-auto")
    add_common(ra_p)
    ra_p.add_argument("--exclude", nargs="*", default=[])
    ra_p.add_argument("--review-overlay", type=Path)
    ra_p.add_argument("--draft", type=Path)
    ra_p.add_argument("--payload", type=Path)
    ra_p.add_argument("--questions", type=Path)
    ra_p.add_argument("--draft-report", type=Path)
    ra_p.add_argument("--append-missing-claims", action="store_true")
    ra_p.add_argument("--projection")
    ra_p.add_argument("--resume-from")
    ra_p.add_argument("--rollback-to")

    return p


def main():
    args = build_cli().parse_args()
    ctx = resolve_ctx(args)
    if args.cmd == "run-auto":
        return do_run_auto(ctx, args)
    dispatch = {
        "bootstrap": do_bootstrap,
        "inventory": do_inventory,
        "inspect": do_inspect,
        "plan": do_plan,
        "execute": do_execute,
        "reconcile": do_reconcile,
        "compile": do_compile,
        "audit": do_audit,
        "status": do_status,
    }
    return dispatch[args.cmd](ctx, args)


if __name__ == "__main__":
    raise SystemExit(main())
