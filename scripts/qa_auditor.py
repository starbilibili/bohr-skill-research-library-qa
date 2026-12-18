"""Audit question coverage and independently bind each sentence to indexed paragraphs."""

import argparse
import re
from pathlib import Path

from common import (
    TraceLogger,
    arr,
    compact_anchors,
    hashfile,
    load,
    obj,
    quote_in_text,
    readlines,
    signature,
    string,
    unique,
    write,
)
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
    for q in arr(questions) or arr(obj(questions).get("questions")):
        q = obj(q)
        key = str(q.get("id") or q.get("question_id") or "")
        text = string(q.get("question"))
        if not key or not text or (key in required and required[key] != text):
            errors.append("custom question mismatch " + key)
        else:
            required[key] = text
    if not required or len(required) < len(inv["questions"]):
        errors.append("no questions or duplicate IDs")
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
    for item in arr(obj(draft).get("answers")) or arr(draft):
        a = obj(item)
        qid = str(a.get("question_id") or a.get("id") or "")
        q = string(a.get("question"))
        if qid in seen or required.get(qid) != q:
            errors.append("question mismatch " + qid)
        seen.add(qid)
        level = string(a.get("uncertainty_level"))
        status = string(a.get("answer_status"))
        boundary = obj(a.get("actionable_boundary"))
        confidence = string(a.get("confidence"))
        items = arr(a.get("statements"))

        def check(ok, reason):
            if not ok:
                errors.append(qid + " " + reason)

        check(bool(items), "no statements")
        check(status in STATUSES, "answer_status")
        check(
            level in LEVELS and (not confidence or confidence in RULES["levels"][level]),
            "uncertainty_level/confidence",
        )
        if level == LEVELS[0]:
            check(status == "answered_grounded", "L1 status")
            if inv["blocking_issues"] or inv["exclude"]:
                scope = string(boundary.get("scope_limitations"))
                check(
                    meaningful(scope)
                    and all(x.split(":", 1)[-1] in scope for x in inv["blocking_issues"] + inv["exclude"]),
                    "unbounded L1",
                )
        if status in RULES["refusal"] or level == LEVELS[2]:
            check(
                status in RULES["refusal"] and level != LEVELS[0] and confidence in ("", "low", "none"),
                "refusal calibration",
            )
            check(meaningful(boundary.get(RULES["missing_required"])), "missing_or_blocked_materials")
        statements = []
        for raw in items:
            s = obj(raw)
            sid = string(s.get("id") or s.get("statement_id"))
            text = string(s.get("text") or s.get("claim"))
            kind = string(s.get("epistemic_type"))
            validity = string(s.get("version_validity"))
            conf = string(s.get("confidence")) or confidence
            note = string(s.get("version_note") or a.get("version_note"))
            check(sid and sid not in ids and text and kind in TYPES, "invalid statement " + sid)
            ids.add(sid)
            check(
                not re.search(r"[。！？!?]\s*\S|(?<!\b[A-Z])\.\s+[A-Z一-龥]", ABBREVIATION.sub("", text)),
                "split sentences " + sid,
            )
            check(conf in (RULES["levels"].get(level) or []), "confidence " + sid)
            refs = arr(s.get("citations"))
            resolved = []
            check(kind == "unknown" or refs, "missing citations " + sid)
            if kind == "unknown" or status in RULES["refusal"]:
                check(
                    level in LEVELS[1:]
                    and conf in ("low", "none")
                    and confidence in ("", "low", "none")
                    and status != "answered_grounded",
                    "unknown calibration " + sid,
                )
                check(
                    meaningful(boundary.get(RULES["missing_required"])), "missing_or_blocked_materials " + sid
                )
                if status in RULES["refusal"]:
                    check(kind == "unknown", "refusal contains assertion " + sid)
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
                    errors.append(f"{qid} {sid} quote/reference/coordinate mismatch {did}")
                    continue
                c = found[0]
                d = docs[did]
                vs = d["version_status"]
                check(d["role"] != "bibliography", "bibliography citation " + sid)
                check(not r.get("path") or r["path"] == d["path"], "wrong path " + sid)
                check(not r.get("version_status") or r["version_status"] == vs, "wrong version status " + sid)
                row = {k: v for k, v in c.items() if k not in ("text", "in_references")}
                row.update(question_id=qid, statement_id=sid, quote=quote, path=d["path"], sha256=d["sha256"])
                resolved.append(row)
                citations.append(row)
                if vs == CURRENT and c["anchor"] in important and not note:
                    notes.append(sid + " review numeric/negation change " + c["anchor"])
                if vs == OLD:
                    check(kind == "historical_fact" and validity == OLD, "superseded misuse " + sid)
                    replacement = d.get("replaced_by")
                    if replacement:
                        target = docs[replacement]
                        labels = (replacement, target["version_id"], target["path"], Path(target["path"]).name)
                        check(any(label and label in note for label in labels), "name replacement " + sid)
                    else:
                        check(note, "name replacement " + sid)
                if vs == "background_only":
                    check(
                        "high" not in (conf, confidence)
                        and status != "answered_grounded"
                        and kind in ("background_context", "inference", "unknown"),
                        "background misuse " + sid,
                    )
                if vs in (AMB, "draft_or_preprint"):
                    check(
                        level != LEVELS[0]
                        and "high" not in (conf, confidence)
                        and status != "answered_grounded",
                        "uncertain version " + sid,
                    )
                if vs in SCOPED:
                    check(level != LEVELS[0] and validity == vs, "scoped version " + sid)
                    check(meaningful(s.get("version_note")), "scope version_note " + sid)
                elif kind == "fact" or validity == CURRENT:
                    check(vs == CURRENT and validity == CURRENT, "not current " + sid)
                if kind != "unknown":
                    check(validity == vs, "version_validity " + sid)
            if kind == "historical_fact":
                check(validity == OLD, "historical validity " + sid)
            if kind == "background_context":
                check(validity == "background_only", "background validity " + sid)
            if level == LEVELS[0]:
                check(kind == "fact" and validity == CURRENT, "L1 requires current fact " + sid)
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
    errors.extend("missing question " + k for k in required if k not in seen)
    return dict(
        answers=answers,
        claims=claims,
        citations=citations,
        blocking_issues=unique(errors),
        advisory_issues=unique(notes),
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
    result = audit(inv, load(w / "version_graph.json"), readlines(w / "chunks.jsonl"), draft, questions)
    write(w / "qa_audit.json", result)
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
