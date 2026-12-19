"""Read slices of the local index and record replayable retrieval evidence."""

import argparse
import json
import re
from pathlib import Path

from common import (
    TraceLogger,
    load,
    normalize,
    readlines,
    signature,
    tokenize_bilingual,
    write,
)
from vault_inventory import TAX, extract_case
from version_and_diff import CURRENT, OLD


def terms(query):
    q = normalize(query).lower()
    for s in TAX["stop"]:
        if not s.isascii():
            q = q.replace(s, " ")
    words = set(tokenize_bilingual(q)) - set(TAX["stop"])
    for group in TAX["synonyms"]:
        if any(x in q for x in group):
            words.update(group)
    return sorted(words)


def retrieve(inv, g, chunks, p):
    scope = dict(
        searched_current_docs=[],
        searched_superseded_docs=[],
        skipped_unreadable_docs=[],
        excluded_references_chunks=0,
        searched_docs=[],
        excluded_superseded_docs=[],
        directory_boundaries=inv["directories"],
        matched_by_status={},
    )
    selected = {}
    hits = []
    words = terms(p.get("search") or "")
    filters = dict(x.split("=", 1) for x in p.get("filter") or [])
    regex = re.compile(p["regex"], re.I) if p.get("regex") else None
    for d in g["documents"]:
        did = d["doc_id"]
        status = d["version_status"]
        if d["status"] != "ok":
            scope["skipped_unreadable_docs"].append({"doc_id": did, "reason": d["status"]})
            continue
        if p.get("doc"):
            if p["doc"] not in (did, d["path"], *d["aliases"]):
                continue
        elif d["representative"] != did and not p.get("chunk"):
            continue
        if p.get("version") and p["version"] not in (d["version_id"], status):
            continue
        if any(str(({**d["metadata"], **d}).get(k)) != v for k, v in filters.items()):
            continue
        if status == OLD and not p.get("include_superseded") and not p.get("diff"):
            scope["excluded_superseded_docs"].append(did)
            continue
        selected[did] = d
        scope["searched_docs"].append(did)
        if status == CURRENT:
            scope["searched_current_docs"].append(did)
        if status == OLD:
            scope["searched_superseded_docs"].append(did)
    for c in chunks:
        if c["doc_id"] not in selected:
            continue
        if p.get("page") and p["page"] != c["page"]:
            continue
        if p.get("chunk") and p["chunk"] not in (c["chunk_id"], c["anchor"]):
            continue
        if c["in_references"] and not p.get("include_references"):
            scope["excluded_references_chunks"] += 1
            continue
        d = selected[c["doc_id"]]
        text = normalize(c["text"], True).lower()
        if regex and not regex.search(c["text"]):
            continue
        tokens = set(tokenize_bilingual(text))
        found = [t for t in words if t in tokens or (not t.isascii() and t in text)]
        exact = bool(p.get("search") and normalize(p["search"]).lower() in text)
        if p.get("search") and not (found or exact):
            continue
        hits.append(
            dict(c, path=d["path"], lineage_id=d["lineage_id"], score=len(found) + 4 * exact, terms=found)
        )
        counts = scope["matched_by_status"]
        counts[c["version_status"]] = counts.get(c["version_status"], 0) + 1
    hits.sort(key=lambda c: (c["version_status"] != CURRENT, -c["score"], c["in_references"]))
    if p.get("diff"):
        hits = [r for r in g["version_diffs"] if r["lineage_id"] == p["diff"]]
    if p.get("audit"):
        hits = {
            "inventory": g["documents"],
            "permissions": inv["inventory_6_dimensions"]["permissions_and_sources"] + inv["directories"],
            "duplicates": g["links"],
            "versions": g["lineages"] + g["conflicts"],
            "exceptions": inv["blocking_issues"]
            + inv["advisory_issues"]
            + g["conflicts"]
            + g["ungrounded_rejected"],
        }[p["audit"]]
    result = dict(retrieval_scope=scope, total=len(hits), hits=hits[: p.get("limit") or 20])
    if not hits:
        result.update(
            retrieval_diagnostics={
                "terms": words,
                "filters": filters,
                "boundaries": inv["blocking_issues"],
                "reason": "no match in selected scope",
            },
            suggested_relaxations=[
                "remove filters or use synonyms",
                "check access and text layers",
                "--include-superseded for history only",
                "--include-references for discovery only",
            ],
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    for key in ("search", "regex", "doc", "version", "chunk", "diff", "task", "questions-out"):
        parser.add_argument("--" + key)
    parser.add_argument("--audit", choices="inventory duplicates versions permissions exceptions".split())
    parser.add_argument("--filter", nargs="+")
    parser.add_argument("--page", type=int)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-chars", type=int, default=3200)
    for key in ("include-references", "include-superseded"):
        parser.add_argument("--" + key, action="store_true")
    a = parser.parse_args()
    if a.max_chars < 0:
        parser.error("--max-chars must be >= 0 (0 disables the stdout budget)")
    w = a.work
    inv = load(w / "vault_inventory.json")
    g = load(w / "version_graph.json")
    chunks = readlines(w / "chunks.json")
    p = {k: v for k, v in vars(a).items() if k not in ("work", "max_chars")}
    try:
        result = retrieve(inv, g, chunks, p)
    except (re.error, ValueError) as e:
        parser.error(str(e))
    if a.questions_out:
        questions = inv["questions"][:]
        if a.task:
            questions = extract_case({"questions": questions}, Path(a.task).read_text("utf-8-sig"))[0]
        write(a.questions_out, questions)
        result["questions"] = questions
    saved_sha256 = signature(result)
    search_path = w / "searches" / (saved_sha256 + ".json")
    write(search_path, result)
    TraceLogger(w).log("library_search", result, signature([g, chunks]), p, scope=result["retrieval_scope"])
    text = json.dumps(result, ensure_ascii=False)
    budget = min(3200, a.max_chars) if a.max_chars > 0 else 0
    if budget == 0 or len(text) <= budget:
        print(text)
        return
    hits = result.get("hits")
    envelope = dict(
        truncated=True,
        saved_path="searches/" + saved_sha256 + ".json",
        saved_sha256=saved_sha256,
        total=result.get("total", 0),
        returned=len(hits) if isinstance(hits, list) else result.get("total", 0),
        preview=text,
    )
    while True:
        serialized = json.dumps(envelope, ensure_ascii=False)
        if len(serialized) <= budget:
            break
        if not envelope["preview"]:
            envelope = dict(truncated=True, saved_path=envelope["saved_path"])
            serialized = json.dumps(envelope, ensure_ascii=False)
            break
        excess = len(serialized) - budget
        envelope["preview"] = envelope["preview"][: max(0, len(envelope["preview"]) - excess - 8)]
    print(serialized)


if __name__ == "__main__":
    main()
