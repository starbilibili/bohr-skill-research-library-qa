"""Audit question coverage and independently bind each sentence to indexed paragraphs."""

import argparse
import re
from pathlib import Path

from common import (
    TraceLogger,
    arr,
    compact_anchors,
    extract_verified_numbers,
    hashfile,
    load,
    obj,
    quote_in_text,
    readlines,
    signature,
    string,
    unique,
    verify_prose_numbers,
    write,
)
from harness_core.bootstrap_skeleton import has_placeholder_guard, overclaim_guard
from harness_core.error_accumulator import ErrorAccumulator
from version_and_diff import AMB, CURRENT, OLD, RULES, SCOPED

LEVELS = list(RULES["levels"])
ABBREVIATION = re.compile(r"\b(?:Dr|Prof|Fig|Eq|Tab|Ref|et\s+al|vs|e\.g|i\.e|No|Vol)\.", re.I)
TYPES = ["fact", "historical_fact", "background_context", "inference", "unknown"]
STATUSES = [
    "answered_grounded",
    "partially_answered",
    "needs_confirmation",
    "conflicting_evidence",
    *RULES["refusal"],
]


def meaningful(v):
    return (
        any(meaningful(x) for x in v)
        if isinstance(v, list)
        else len(string(v)) >= 3
        and string(v).lower() not in ("none", "unknown", "n/a", "无资料", "不知道", "缺证据")
    )


def cell(s):
    return str(s).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def statement_line(s):
    return (
        "| "
        + " | ".join(
            cell(v)
            for v in (
                s["question_id"],
                s["id"],
                s["text"],
                s["epistemic_type"],
                s["version_validity"],
                s["confidence"],
                compact_anchors([c["anchor"] for c in s["citations"]]),
                s["version_note"],
            )
        )
        + " |"
    )


def audit(inv, g, chunks, draft, questions=None):
    required = {q["id"]: q["question"] for q in inv["questions"]}
    errors = []
    notes = []
    answers = []
    claims = []
    citations = []
    seen = set()
    ids = set()
    acc = ErrorAccumulator("qa_auditor")

    def add_err(code, msg, path="$", fix_hint=""):
        errors.append(msg)
        acc.add(code, msg, path=path, fix_hint=fix_hint)

    for q in arr(questions) or arr(obj(questions).get("questions")):
        q = obj(q)
        key = str(q.get("id") or q.get("question_id") or "")
        text = string(q.get("question"))
        if not key or not text or (key in required and required[key] != text):
            add_err(
                "QUESTION_MISMATCH",
                "custom question mismatch " + key,
                path="$.questions",
                fix_hint="Preserve original question IDs and exact question wording from extracted_questions.json.",
            )
        else:
            required[key] = text
    if not required or len(required) < len(inv["questions"]):
        add_err(
            "NO_QUESTIONS",
            "no questions or duplicate IDs",
            path="$.questions",
            fix_hint="Provide non-empty unique question_id entries matching task/case questions.",
        )

    for tok in has_placeholder_guard(draft):
        add_err(
            "PLACEHOLDER_TOKEN",
            "placeholder token " + tok,
            path="$.answers",
            fix_hint="Replace all TODO/TBD/PLACEHOLDER tokens with grounded findings or explicit L3 refusal.",
        )
    for ov in overclaim_guard(draft):
        add_err(
            "CAUSAL_OVERCLAIM",
            "overclaim " + ov,
            path="$.answers",
            fix_hint="Remove causal/definitive overclaim words or scope them explicitly with negation/qualification.",
        )

    docs = {d["doc_id"]: d for d in g["documents"]}
    index = {}
    for c in chunks:
        index.setdefault((c["doc_id"], c["version_id"], c["page"]), []).append(c)
    important = {
        x["after"]["anchor"]
        for pair in g["version_diffs"]
        for x in pair["changes"]
        if x["numeric_changed"] or x["negation_changed"] or x["threshold_changed"]
    }
    doc_meta_texts = [
        *[string(d.get("version_id")) for d in g["documents"]],
        *[string(d.get("path")) for d in g["documents"]],
    ]

    for item in arr(obj(draft).get("answers")) or arr(draft):
        a = obj(item)
        qid = str(a.get("question_id") or a.get("id") or "")
        q = string(a.get("question"))
        if qid in seen or required.get(qid) != q:
            add_err(
                "QUESTION_MISMATCH",
                "question mismatch " + qid,
                path=f"$.answers[{qid}]",
                fix_hint="Copy exact question_id and question string from $W/qa_draft_skeleton.json.",
            )
        seen.add(qid)
        level = string(a.get("uncertainty_level"))
        status = string(a.get("answer_status"))
        boundary = obj(a.get("actionable_boundary"))
        confidence = string(a.get("confidence"))
        items = arr(a.get("statements"))

        def check(ok, reason, code="QA_RULE", hint=""):
            if not ok:
                add_err(code, qid + " " + reason, path=f"$.answers[{qid}]", fix_hint=hint)

        check(bool(items), "no statements", "EMPTY_STATEMENTS", "Provide at least one statement per answer.")
        check(
            status in STATUSES,
            "answer_status",
            "INVALID_ANSWER_STATUS",
            "Use one of: " + ", ".join(STATUSES),
        )
        check(
            level in LEVELS and (not confidence or confidence in RULES["levels"][level]),
            "uncertainty_level/confidence",
            "CONFIDENCE_CALIBRATION",
            "L1_actionable allows high/medium; L2 allows medium/low/none; L3 allows low/none.",
        )
        if level == LEVELS[0]:
            check(
                status == "answered_grounded",
                "L1 status",
                "L1_STATUS",
                "L1_actionable requires answer_status=answered_grounded.",
            )
            if inv["blocking_issues"] or inv["exclude"]:
                raw_scope = boundary.get("scope_limitations")
                scope = "；".join(string(x) for x in raw_scope) if isinstance(raw_scope, list) else string(raw_scope)
                check(
                    meaningful(scope)
                    and all(x.split(":", 1)[-1] in scope for x in inv["blocking_issues"] + inv["exclude"]),
                    "unbounded L1",
                    "UNBOUNDED_L1",
                    "List every blocked/excluded file name inside actionable_boundary.scope_limitations.",
                )
        if status in RULES["refusal"] or level == LEVELS[2]:
            check(
                status in RULES["refusal"] and level != LEVELS[0] and confidence in ("", "low", "none"),
                "refusal calibration",
                "REFUSAL_CALIBRATION",
                "Refusal/L3 requires answer_status in insufficient_evidence|blocked_by_access_or_format, L2/L3, confidence low|none.",
            )
            check(
                meaningful(boundary.get(RULES["missing_required"])),
                "missing_or_blocked_materials",
                "MISSING_MATERIALS_BOUNDARY",
                "Populate actionable_boundary.missing_or_blocked_materials with concrete missing items.",
            )
        statements = []
        for raw in items:
            s = obj(raw)
            sid = string(s.get("id") or s.get("statement_id"))
            text = string(s.get("text") or s.get("claim"))
            kind = string(s.get("epistemic_type"))
            validity = string(s.get("version_validity"))
            conf = string(s.get("confidence")) or confidence
            note = string(s.get("version_note") or a.get("version_note"))
            check(
                sid and sid not in ids and text and kind in TYPES,
                "invalid statement " + sid,
                "INVALID_STATEMENT",
                "Ensure unique statement id, non-empty text, and epistemic_type in " + ", ".join(TYPES),
            )
            ids.add(sid)
            check(
                not re.search(r"[。！？!?]\s*\S|(?<!\b[A-Z])\.\s+[A-Z一-龥]", ABBREVIATION.sub("", text)),
                "split sentences " + sid,
                "MULTI_SENTENCE_STATEMENT",
                "Split multi-sentence prose into separate atomic statements (S1, S2, ...).",
            )
            allowed_confs = RULES["levels"].get(level) or []
            check(
                conf in allowed_confs,
                "confidence " + sid,
                "STATEMENT_CONFIDENCE",
                f"Match statement confidence to {level}: {allowed_confs}.",
            )
            refs = arr(s.get("citations"))
            resolved = []
            cited_chunks = []
            claim_quotes = []
            check(
                kind == "unknown" or refs,
                "missing citations " + sid,
                "MISSING_CITATIONS",
                "Non-unknown statements require at least one grounded citation with doc_id/version_id/page/quote.",
            )
            if kind == "unknown" or status in RULES["refusal"]:
                check(
                    level in LEVELS[1:]
                    and conf in ("low", "none")
                    and confidence in ("", "low", "none")
                    and status != "answered_grounded",
                    "unknown calibration " + sid,
                    "UNKNOWN_CALIBRATION",
                    "unknown/refusal statements require L2/L3, confidence low|none, and status != answered_grounded.",
                )
                check(
                    meaningful(boundary.get(RULES["missing_required"])),
                    "missing_or_blocked_materials " + sid,
                    "MISSING_MATERIALS_BOUNDARY",
                    "Populate actionable_boundary.missing_or_blocked_materials.",
                )
                if status in RULES["refusal"]:
                    check(
                        kind == "unknown",
                        "refusal contains assertion " + sid,
                        "REFUSAL_ASSERTION",
                        "Under refusal answer_status, every statement must have epistemic_type=unknown (use partially_answered to mix grounded + unknown).",
                    )
            for ref in refs:
                r = obj(ref)
                did = string(r.get("doc_id"))
                ver = string(r.get("version_id"))
                page = r.get("page")
                quote = string(r.get("quote"))
                matches = index.get((did, ver, page), []) if type(page) == int else []
                found = [
                    c
                    for c in matches
                    if not c["in_references"]
                    and all(
                        r.get(k) is None or r[k] == c[k]
                        for k in ("anchor", "chunk_id", "paragraph", "line_start", "line_end", "section")
                    )
                    and quote_in_text(quote, c["text"])
                ]
                if len(found) != 1 or docs[did]["status"] != "ok":
                    add_err(
                        "CITATION_MISMATCH",
                        f"{qid} {sid} quote/reference/coordinate mismatch {did}",
                        path=f"$.answers[{qid}].statements[{sid}].citations",
                        fix_hint="Verify doc_id, version_id, page, optional paragraph/anchor, and verbatim non-reference quote via inspect.",
                    )
                    continue
                c = found[0]
                d = docs[did]
                vs = d["version_status"]
                check(
                    d["role"] != "bibliography",
                    "bibliography citation " + sid,
                    "BIBLIOGRAPHY_CITATION",
                    "Do not cite bibliography files as evidence.",
                )
                check(
                    not r.get("path") or r["path"] == d["path"],
                    "wrong path " + sid,
                    "WRONG_PATH",
                    "Match citation path to library_manifest.",
                )
                check(
                    not r.get("version_status") or r["version_status"] == vs,
                    "wrong version status " + sid,
                    "WRONG_VERSION_STATUS",
                    "Match citation version_status to version_graph.",
                )
                row = {k: v for k, v in c.items() if k not in ("text", "in_references")}
                row.update(question_id=qid, statement_id=sid, quote=quote, path=d["path"], sha256=d["sha256"])
                resolved.append(row)
                cited_chunks.append(c)
                if quote:
                    claim_quotes.append(quote)
                citations.append(row)
                if vs == CURRENT and c["anchor"] in important and not note:
                    notes.append(sid + " review numeric/negation change " + c["anchor"])

            if resolved:
                cited_statuses = [docs[r["doc_id"]]["version_status"] for r in resolved]
                distinct = set(cited_statuses)
                if OLD in distinct:
                    if distinct == {OLD}:
                        check(
                            kind == "historical_fact" and validity == OLD,
                            "superseded misuse " + sid,
                            "SUPERSEDED_MISUSE",
                            "Superseded documents only support epistemic_type=historical_fact and version_validity=superseded.",
                        )
                    else:
                        check(
                            kind != "fact" and level != LEVELS[0],
                            "superseded misuse " + sid,
                            "SUPERSEDED_MISUSE",
                            "Superseded co-citation cannot back L1 fact.",
                        )
                    for r in resolved:
                        d = docs[r["doc_id"]]
                        if d["version_status"] == OLD:
                            replacement = d.get("replaced_by")
                            if replacement:
                                target = docs[replacement]
                                labels = (replacement, target["version_id"], target["path"], Path(target["path"]).name)
                                check(
                                    any(label and label in note for label in labels),
                                    "name replacement " + sid,
                                    "MISSING_REPLACEMENT_NOTE",
                                    "Name the replacing document or version_id inside version_note.",
                                )
                            else:
                                check(
                                    note,
                                    "name replacement " + sid,
                                    "MISSING_REPLACEMENT_NOTE",
                                    "Explain replacement status inside version_note.",
                                )
                if "background_only" in distinct:
                    bg_types = ("background_context", "inference", "unknown") if distinct == {"background_only"} else (
                        "background_context", "inference", "fact", "unknown"
                    )
                    check(
                        "high" not in (conf, confidence)
                        and status != "answered_grounded"
                        and kind in bg_types
                        and (distinct == {"background_only"} or level != LEVELS[0]),
                        "background misuse " + sid,
                        "BACKGROUND_MISUSE",
                        "background_only citations disallow high confidence, answered_grounded, and L1_actionable.",
                    )
                if AMB in distinct or "draft_or_preprint" in distinct:
                    check(
                        level != LEVELS[0]
                        and "high" not in (conf, confidence)
                        and status != "answered_grounded",
                        "uncertain version " + sid,
                        "UNCERTAIN_VERSION",
                        "ambiguous/draft citations disallow L1_actionable, high confidence, and answered_grounded.",
                    )
                if any(vs in SCOPED for vs in distinct):
                    check(
                        level != LEVELS[0] and validity in distinct,
                        "scoped version " + sid,
                        "SCOPED_VERSION",
                        "erratum/supplement citations disallow L1_actionable and require version_validity matching cited status.",
                    )
                    check(
                        meaningful(note),
                        "scope version_note " + sid,
                        "SCOPED_VERSION_NOTE",
                        "Explain the erratum/supplement scope in version_note.",
                    )
                elif kind == "fact" or validity == CURRENT:
                    if distinct == {CURRENT}:
                        check(
                            validity == CURRENT,
                            "not current " + sid,
                            "NOT_CURRENT",
                            "L1/current facts must cite current_effective documents.",
                        )
                    else:
                        check(
                            CURRENT in distinct and level != LEVELS[0],
                            "not current " + sid,
                            "NOT_CURRENT",
                            "Co-cited non-current documents cannot back L1_actionable.",
                        )
                if kind != "unknown":
                    if len(distinct) == 1:
                        check(
                            validity == cited_statuses[0],
                            "version_validity " + sid,
                            "VERSION_VALIDITY_MISMATCH",
                            "Match statement version_validity to cited document version_status.",
                        )
                    else:
                        check(
                            validity in distinct,
                            "version_validity " + sid,
                            "VERSION_VALIDITY_MISMATCH",
                            "Set version_validity to one of cited documents version_status values.",
                        )

            if kind == "historical_fact":
                check(validity == OLD, "historical validity " + sid, "HISTORICAL_VALIDITY")
            if kind == "background_context":
                check(validity == "background_only", "background validity " + sid, "BACKGROUND_VALIDITY")
            if level == LEVELS[0]:
                check(
                    kind == "fact" and validity == CURRENT,
                    "L1 requires current fact " + sid,
                    "L1_CURRENT_FACT",
                    "L1_actionable requires epistemic_type=fact and version_validity=current_effective.",
                )

            if kind == "unknown" and not resolved:
                scoped_verified = extract_verified_numbers([], [q, *doc_meta_texts])
            else:
                scoped_verified = extract_verified_numbers(
                    cited_chunks,
                    [*claim_quotes, q, *[docs[r["doc_id"]].get("version_id", "") for r in resolved]],
                )
            for perr in verify_prose_numbers(text, {}, quotes=claim_quotes, verified=scoped_verified):
                add_err(
                    "PROSE_NUMBER_UNVERIFIED",
                    f"{qid} {sid} prose number {perr}",
                    path=f"$.answers[{qid}].statements[{sid}].text",
                    fix_hint="Only cite numbers present in this statement verified citations/quotes or question context.",
                )

            st = dict(
                question_id=qid,
                id=sid,
                text=text,
                epistemic_type=kind,
                version_validity=validity,
                confidence=conf,
                version_note=note,
                citations=resolved,
            )
            statements.append(st)
            claims.append(st)
        answers.append(
            dict(
                question_id=qid,
                question=q,
                answer_status=status,
                uncertainty_level=level,
                confidence=confidence,
                actionable_boundary=boundary,
                statements=statements,
            )
        )
    for k in required:
        if k not in seen:
            add_err(
                "MISSING_QUESTION",
                "missing question " + k,
                path=f"$.answers[{k}]",
                fix_hint="Include all required questions from $W/qa_draft_skeleton.json.",
            )
    return dict(
        answers=answers,
        claims=claims,
        citations=citations,
        blocking_issues=unique(errors),
        advisory_issues=unique(notes),
        error_details=acc.to_dict()["error_details"],
        coverage=dict(expected=len(required), matched=len(seen & required.keys())),
        verified=not errors,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("work", "case", "draft", "questions"):
        p.add_argument("--" + k, type=Path, required=k != "questions")
    a = p.parse_args()
    w = a.work
    inv = load(w / "vault_inventory.json")
    if hashfile(a.case) != inv["case_sha256"]:
        p.error("case changed")
    draft = load(a.draft)
    questions = load(a.questions) if a.questions else inv["questions"]
    write(
        w / "audit_input.json",
        dict(
            draft=draft,
            questions=questions,
            draft_path=str(a.draft.resolve()),
            questions_path=str(a.questions.resolve()) if a.questions else "",
        ),
    )
    result = audit(inv, load(w / "version_graph.json"), readlines(w / "chunks.json"), draft, questions)
    write(w / "qa_audit.json", result)
    write(
        w / "blocking_issues.json",
        dict(
            stage="qa_auditor",
            blocking_issues=result["blocking_issues"],
            error_details=result["error_details"],
        ),
    )
    write(
        w / "verified_qa_snippet.md",
        "\n".join(map(statement_line, result["claims"])) + "\n" if result["verified"] else "BLOCKED\n",
    )
    TraceLogger(w).log(
        "qa_auditor", result, signature(draft), vars(a), "ok" if result["verified"] else "blocked"
    )
    print(result["coverage"], result["blocking_issues"])
    return 0 if result["verified"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
