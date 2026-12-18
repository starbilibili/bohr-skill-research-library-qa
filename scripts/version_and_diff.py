#!/usr/bin/env python3
"""Resolve document families, compare paragraphs and optionally publish a reversible copy."""

import argparse
import contextlib
import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
import copy
import difflib
import itertools
import re
from collections import defaultdict

from common import (
    ROOT,
    TraceLogger,
    arr,
    csv_text,
    lines,
    normalize,
    obj,
    quote_in_text,
    signature,
    string,
    tokenize_bilingual,
    unique,
    write,
)
from vault_inventory import chunks_for, summarize



def digest(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"not a regular file: {path}")
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def safe(root, relative):
    if root.is_symlink():
        raise ValueError(f"symlink root: {root}")
    path = Path(relative)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError(f"unsafe path: {relative!r}")
    for part in path.parts:
        root /= part
        if root.is_symlink():
            raise ValueError(f"symlink component: {root}")
    return root


def sync_folder(folder):
    if hasattr(os, "O_DIRECTORY"):
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def save(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            try:
                os.chmod(staged, 0o644)
            except OSError:
                pass
            os.replace(staged, path)
            sync_folder(path.parent)
        finally:
            staged.unlink(missing_ok=True)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


@contextlib.contextmanager
def locked(output):
    path = safe(output, "_index/.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if not path.stat().st_size:
                stream.write(b"\n")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield


def stage_copy(source, staged, expected):
    staged.parent.mkdir(parents=True, exist_ok=True)
    with staged.open("xb") as output, source.open("rb") as input_file:
        shutil.copyfileobj(input_file, output, length=1024 * 1024)
        output.flush()
        os.fsync(output.fileno())
    try:
        shutil.copystat(source, staged)
    except OSError:
        os.chmod(staged, stat.S_IMODE(source.stat().st_mode))
    staged.chmod((stat.S_IMODE(staged.stat().st_mode) & 0o777) | stat.S_IWUSR)
    if digest(staged) != expected:
        raise ValueError("staged content failed SHA-256 verification")


def publish(staged, destination, remember=None):
    """Called under the output lock. Persist staging identity before a rename."""
    try:
        os.link(staged, destination)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV}:
            raise
        if remember:
            remember(staged.stat())
        if os.path.lexists(destination):
            raise FileExistsError(f"destination appeared during publication: {destination}")
        os.replace(staged, destination)
    sync_folder(destination.parent)


def already_published(row, staged, destination):
    if not destination.exists():
        return False
    if staged.exists():
        return staged.samefile(destination)
    info = destination.lstat()
    return row.get("rename_identity") == [info.st_dev, info.st_ino]


def restore(source, destination, expected, original_mode):
    source.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".curator-restore-", dir=source.parent) as folder:
        staged = Path(folder) / "file"
        stage_copy(destination, staged, expected)
        if original_mode:
            staged.chmod(int(original_mode, 8))
        publish(staged, source)


def verify_writable_parent(path):
    parent = path.parent
    while not parent.exists():
        parent = parent.parent
    mode = parent.stat().st_mode
    if (
        not stat.S_ISDIR(mode)
        or not os.access(parent, os.W_OK | os.X_OK)
        or (os.name != "nt" and not mode & 0o222)
    ):
        raise PermissionError(f"target directory is not writable: {parent}")


def rollback(output, dry_run):
    journal_path = safe(output, "_index/transactions.json")
    journal = load(journal_path)
    if str(output) != journal["output_root"]:
        raise ValueError("rollback output root differs from journal")
    root = Path(journal["input_root"])
    mode = journal["mode"]
    ready, issues = [], []
    for row in reversed(list(journal["operations"].values())):
        if row["state"] not in {"applied", "pending", "restoring"}:
            continue
        try:
            source = safe(root, row["source"])
            destination = safe(output, row["destination"])
            staged = destination.with_name(".curator-" + row["id"] + ".part")
            if staged.is_symlink():
                raise ValueError("staging path is a symlink")
            expected = row["sha256"]
            if staged.exists() and digest(staged) != expected:
                raise ValueError("staging file changed")
            written = row["state"] in {"applied", "restoring"} or already_published(row, staged, destination)
            if source.exists() and digest(source) != expected:
                raise ValueError("source has changed")
            if not source.exists() and (mode == "copy" or not written):
                raise ValueError("source is missing")
            if written and destination.exists() and digest(destination) != expected:
                raise ValueError("destination hash differs")
            if written and not destination.exists() and not (row["state"] == "restoring" and source.exists()):
                raise ValueError("managed destination is missing")
            if written and destination.exists():
                verify_writable_parent(destination)
            if mode == "move" and not source.exists():
                verify_writable_parent(source)
            ready.append((row, source, destination, staged, written))
        except (OSError, ValueError) as exc:
            issues.append({"source": row["source"], "reason": str(exc)})
    if not dry_run and not issues:
        for row, source, destination, staged, written in ready:
            try:
                if written:
                    row["state"] = "restoring"
                    save(journal_path, journal)
                    if mode == "move" and not source.exists():
                        restore(source, destination, row["sha256"], row.get("original_mode"))
                    if digest(source) != row["sha256"]:
                        raise ValueError("restored source failed SHA-256 verification")
                    if destination.exists() and digest(destination) != row["sha256"]:
                        raise ValueError("destination changed")
                    destination.unlink(missing_ok=True)
                    sync_folder(destination.parent)
                staged.unlink(missing_ok=True)
                row["state"] = "rolled_back"
                save(journal_path, journal)
            except (OSError, ValueError) as exc:
                issues.append({"source": row["source"], "reason": str(exc)})
                break
    status = "blocked" if issues else "verified" if dry_run else "rolled_back"
    return {
        "status": status,
        "dry_run": dry_run,
        "mode": mode,
        "checked_operations": len(ready),
        "issues": issues,
    }


def apply_operation(row, source, destination, expected, mode, journal, path):
    staged = destination.with_name(".curator-" + row["id"] + ".part")
    if staged.is_symlink():
        raise ValueError("staging path is a symlink")
    if staged.exists() and digest(staged) != expected:
        raise ValueError("staging file changed")
    if row["state"] == "applied":
        if digest(destination) != expected:
            raise ValueError("existing managed destination hash differs")
        if mode == "copy" and digest(source) != expected:
            raise ValueError("copy source hash differs")
        if mode == "move" and source.exists():
            raise ValueError("source unexpectedly exists after move")
        staged.unlink(missing_ok=True)
        return
    resumed = row["state"] == "pending"
    linked = resumed and already_published(row, staged, destination)
    if destination.exists() and not linked:
        raise FileExistsError(f"unmanaged destination exists: {destination}")
    if not linked or source.exists():
        if digest(source) != expected:
            raise ValueError("source changed since inventory")
    if not resumed and staged.exists():
        raise FileExistsError(f"unmanaged staging path exists: {staged}")
    row["state"] = "pending"
    save(path, journal)
    if not linked:
        staged.unlink(missing_ok=True)
        stage_copy(source, staged, expected)

        def remember(info):
            row["rename_identity"] = [info.st_dev, info.st_ino]
            save(path, journal)

        publish(staged, destination, remember)
    if digest(destination) != expected:
        raise ValueError("destination SHA-256 verification failed")
    if mode == "move" and source.exists():
        if digest(source) != expected:
            raise ValueError("source changed before move")
        source.unlink()
        sync_folder(source.parent)
    row["state"] = "applied"
    save(path, journal)
    staged.unlink(missing_ok=True)


RULES = load(ROOT / "config/version_and_qa_rules.yaml")
CURRENT = "current_effective"
OLD = "superseded"
AMB = "ambiguous_version"
SCOPED = ("erratum_or_corrigendum", "companion_supplement")
VER = r"(?i)(?:^|[^a-z0-9])(?:version|ver|v)[ _.-]*(\d+(?:\.\d+)*)"


def version(v):
    v = str(v or "").strip().lower()
    m = re.search(VER, v)
    return (
        "v" + m[1]
        if m
        else "v" + v
        if re.fullmatch(r"\d+(\.\d+)*", v)
        else re.sub(r"[^\w.-]+", "-", v).strip("-")
    )


def statuses(v):
    return [
        k
        for k, pat in RULES["statuses"].items()
        if re.search("(?:^|[^a-z])(?:" + k + "|" + pat + ")(?![a-z])", str(v), re.I)
    ]


def norm(s):
    return re.sub(r"[\W_]+", "", normalize(str(s or "")).lower())


def family(d):
    stem = re.split(VER, Path(d["path"]).stem)[0]
    return norm(
        re.sub(
            r"(?i)[_ -](?:current|final|superseded|draft|preprint|alias|copy|vor|supplement|erratum)$",
            "",
            stem,
        )
    )


def similarity(a, b):
    x = set(tokenize_bilingual(a))
    y = set(tokenize_bilingual(b))
    return len(x & y) / max(1, len(x | y))


def relationship(a, b):
    x, y = a["metadata"], b["metadata"]
    if a.get("family") and a["family"] == b.get("family"):
        return "admin"
    for key in ["doi", "arxiv"]:

        def ident(m):
            val = str(m.get(key) or "").lower().strip()
            return (
                re.sub(r"v\d+$", "", val)
                if key == "arxiv"
                else re.sub(r"^https?://(?:dx\.)?doi.org/", "", val)
            )

        if ident(x) and ident(x) == ident(y):
            return "L2_" + key

    def author(m):
        return norm(re.split(r",|;| and |、", str(m.get("authors") or ""))[0])

    def year(m):
        return int(str(m["year"])[:4]) if re.match(r"^\d{4}", str(m.get("year"))) else 0

    if (
        norm(x.get("title"))
        and norm(x["title"]) == norm(y.get("title"))
        and author(x)
        and author(x) == author(y)
        and year(x)
        and abs(year(x) - year(y)) <= 1
    ):
        return "L3_title_author_year"
    if family(a) and family(a) == family(b):
        if a["role"] != b["role"]:
            return ""
        if any(d["version_status"] in ("draft_or_preprint", *SCOPED) for d in (a, b)):
            return "related_role"
        if a["version_id"] != b["version_id"] and Path(a["path"]).parent == Path(b["path"]).parent:
            return "version_series"
        if similarity(a["_text"], b["_text"]) >= 0.8:
            return "L3_candidate"
    return ""


def paragraph_diff(left, right):
    # Pair identical passages in occurrence order. For large sections, compare
    # only nearby relative positions and matching word signatures.
    from collections import deque

    positions = defaultdict(deque)
    for j, y in enumerate(right):
        positions[normalize(y["text"])].append(j)
    pairs = []
    available = set(range(len(right)))
    unmatched = []
    for i, x in enumerate(left):
        matches = positions[normalize(x["text"])]
        if not matches:
            unmatched.append(i)
        else:
            j = matches.popleft()
            available.remove(j)
            if i != j or x["section"] != right[j]["section"]:
                pairs.append(("moved", x, right[j]))
    scores = []
    large = len(unmatched) * len(available) > 1600
    signatures = defaultdict(list)

    def skeleton(c):
        return tuple(t for t in tokenize_bilingual(c["text"]) if not t[0].isdigit())[:12]

    if large:
        for j in sorted(available):
            signatures[skeleton(right[j])].append(j)
    for i in unmatched:
        x = left[i]
        candidates = available
        if large:
            target = round(i * len(right) / len(left))
            near = set(range(target - 5, target + 6)) | set(range(i - 3, i + 4))
            candidates = (near | set(signatures[skeleton(x)][:4])) & available
        for j in sorted(candidates):
            y = right[j]
            a, b = x["text"][:800], y["text"][:800]
            if max(len(a), len(b)) > 200:
                a, b = tokenize_bilingual(a), tokenize_bilingual(b)
            score = difflib.SequenceMatcher(None, a, b).ratio()
            if score >= 0.38 or (x["section"] and x["section"] == y["section"] and i == j):
                scores.append((-score - 0.12 * (x["section"] == y["section"]), abs(i - j), i, j))
    for _, __, i, j in sorted(scores):
        if i in unmatched and j in available:
            unmatched.remove(i)
            available.remove(j)
            pairs.append(("modified", left[i], right[j]))
    pairs.extend(("deleted", left[i], {}) for i in unmatched)
    pairs.extend(("added", {}, right[j]) for j in sorted(available))
    changes = []
    for kind, x, y in pairs:

        def summary(c):
            t = c.get("text") or ""
            return dict(
                anchor=c.get("anchor"),
                snippet=t[:360],
                numbers=re.findall(r"[+-]?\d+(?:\.\d+)?%?", t),
                negations=re.findall(
                    r"\b(?:not|no|never|replaced|prohibited|forbidden)\b|禁止|不得|取消|不再|不可", t, re.I
                ),
            )

        before, after = summary(x), summary(y)
        changes.append(
            dict(
                kind=kind,
                before=before,
                after=after,
                numeric_changed=before["numbers"] != after["numbers"],
                negation_changed=before["negations"] != after["negations"],
                threshold_changed=bool(
                    re.search(r"阈值|threshold|上限|[<>≤≥]", str([x.get("text"), y.get("text")]), re.I)
                )
                and kind != "moved",
            )
        )
    return changes


def build(inv, pages, overlay):
    docs = copy.deepcopy(inv["documents"])
    conflicts = []
    resolved = []
    advisory = []
    rejected = []
    accepted = []
    links = []
    groups = defaultdict(list)
    index = {d["doc_id"]: d for d in docs}

    def match(path):
        if not string(path):
            return None
        found = [d for d in docs if d["path"] == path or path.endswith("/" + d["path"])]
        if not found:
            found = [d for d in docs if Path(d["path"]).name == Path(path).name]
        return found[0] if len(found) == 1 else None

    for d in docs:
        did = d["doc_id"]
        d.update(
            aliases=[],
            version_evidence=[],
            bibliography=[],
            _text="\n".join("\n".join(ls) for _, ls in pages.get(did) or []),
        )
        groups[d["sha256"] or did].append(d)
    for r in inv["admin_rows"]:
        d = match(r["file"])
        if not d:
            conflicts.append(dict(kind="unresolved_admin", evidence=r))
            continue
        d["version_evidence"].append(dict(r, origin="admin"))
        if r.get("alias"):
            d["aliases"].extend(re.split("[;,，]", r["alias"]))
        if r.get("family"):
            d["family"] = r["family"]
    for r in inv["bibliography"]:
        paths = arr(r.get("attachments")) or [r.get("file")]
        for path in paths:
            d = match(path)
            if not d:
                continue
            d["bibliography"].append(r)
            for key in ("title", "authors", "author", "year", "doi", "arxiv"):
                if r.get(key):
                    d["metadata"].setdefault("authors" if key == "author" else key, r[key])
    if overlay and not (isinstance(overlay, list) or isinstance(obj(overlay).get("overrides"), list)):
        rejected.append({"reason": "malformed overlay"})
    for review in arr(overlay) or arr(obj(overlay).get("overrides")):
        r = obj(review)
        d = index.get(string(r.get("doc_id")))
        src = index.get(string(r.get("source_doc_id"))) if r.get("source_doc_id") else d
        excerpt = string(r.get("excerpt"))
        # A real quote about another topic must not grant current status.
        new_status = string(r.get("version_status"))
        new_version = version(r.get("version_id"))
        grounded = bool(
            d
            and src
            and any(
                not c["in_references"] and quote_in_text(excerpt, c["text"])
                for c in chunks_for(src, pages.get(src["doc_id"]) or [])
            )
        )
        if (
            not grounded
            or (src != d and Path(d["path"]).name not in excerpt)
            or (new_status and new_status not in statuses(excerpt))
            or (new_version and not quote_in_text(new_version, excerpt.lower()))
            or any(not quote_in_text(str(value), excerpt) for value in obj(r.get("metadata")).values())
        ):
            rejected.append(review)
            continue
        accepted.append(r)
        d["metadata"].update(obj(r.get("metadata")))
        d["version_evidence"].insert(
            0,
            dict(
                origin="review", version=new_version, status=new_status, excerpt=excerpt,
                source_doc_id=src["doc_id"],
            ),
        )
        d["aliases"].extend(x for x in arr(r.get("aliases")) if string(x))
    reps = []
    for members in groups.values():
        members.sort(
            key=lambda d: (
                not d["version_evidence"],
                bool(re.search("alias|copy|副本", d["path"], re.I)),
                d["path"],
            )
        )
        rep = members[0]
        reps.append(rep)
        evidence = []
        aliases = []
        for d in members:
            aliases.extend([d["path"], *d["aliases"]])
            evidence.extend(d["version_evidence"])
            m = d["metadata"]
            stem = Path(d["path"]).stem
            for r in d["header_evidence"]:
                evidence.append(dict(origin="header", **r, **{r["field"]: r["value"]}))
            if re.search(r"v\d+$", string(m.get("arxiv"))):
                evidence.append(dict(origin="header", version=re.search(r"v\d+$", m["arxiv"])[0]))
            evidence.append(
                dict(origin="filename", version=version(stem) if re.search(VER, stem) else "", status=stem)
            )
            if d != rep:
                links.append(dict(kind="L1_sha256", source=d["doc_id"], target=rep["doc_id"]))
                rep["metadata"] = {**m, **rep["metadata"]}
                rep["bibliography"].extend(d["bibliography"])
                if d.get("family"):
                    rep.setdefault("family", d["family"])
        evidence.sort(key=lambda e: RULES["priority"].index(e["origin"]))

        def candidates(key):
            vals = []
            for r in evidence:
                if r["origin"] == "review":
                    if r.get(key):
                        vals.append(r[key])
                elif key == "status":
                    vals.extend(statuses(r.get("status") or r.get("type") or r.get("version")))
                elif key == "version" and r.get(key):
                    vals.append(version(r[key]))
                elif key != "version" and r.get(key):
                    vals.append(str(r[key]).lower())
            return unique(vals)

        labels = {k: candidates(k) for k in ("version", "status", "year", "type")}
        decisions = {}
        for key in ("version", "status"):
            reviews = unique([r[key] for r in evidence if r["origin"] == "review" and r.get(key)])
            if len(reviews) == 1 and len(labels[key]) > 1:
                decisions[key] = reviews[0]
                labels[key] = reviews
        if decisions:
            resolved.append(dict(doc_id=rep["doc_id"], kind="inconsistent_labels", fields=list(decisions),
                                 decision=decisions, evidence=evidence))
            advisory.append("resolved_conflict:" + rep["doc_id"] + ":" + ",".join(decisions))
        vs, ss = labels["version"], labels["status"]
        bad = [k for k, values in labels.items() if len(values) > 1]
        if bad:
            conflicts.append(
                dict(doc_id=rep["doc_id"], kind="inconsistent_labels", fields=bad, evidence=evidence)
            )
        default = "background_only" if rep["role"] in ("administrative_note", "bibliography") else AMB
        for d in members:
            d.update(
                representative=rep["doc_id"],
                aliases=unique(aliases),
                version_evidence=evidence,
                version_id=(vs or ["unversioned"])[0],
                version_status=AMB if bad else (ss or [default])[0],
                _fixed=bool(ss or bad),
            )
    parent = {d["doc_id"]: d["doc_id"] for d in reps}

    def find(k):
        while k != parent[k]:
            k = parent[k]
        return k

    for a, b in itertools.combinations(reps, 2):
        if a["status"] != "ok" or b["status"] != "ok":
            continue
        kind = relationship(a, b)
        if kind:
            u, v = a["doc_id"], b["doc_id"]
            links.append(dict(kind=kind, source=u, target=v))
            if kind != "L3_candidate":
                parent[find(v)] = find(u)
    families = defaultdict(list)
    for d in reps:
        families[find(d["doc_id"])].append(d)
    lineages = []

    def order(d):
        return (
            d["version_status"] in SCOPED,
            tuple(map(int, re.findall(r"\d+", d["version_id"]))),
            d["version_status"] == CURRENT,
            d["doc_id"],
        )

    for key, members in families.items():
        members.sort(key=order)
        lid = "L-" + key
        sequence = [d for d in members if d["version_status"] in (CURRENT, OLD, AMB) and d["status"] == "ok"]
        currents = [d for d in sequence if d["version_status"] == CURRENT]
        if len(currents) > 1 or (
            currents and any(order(d)[1] > order(currents[0])[1] for d in sequence if order(currents[0])[1])
        ):
            conflicts.append(dict(kind="competing_effective", evidence=[d["doc_id"] for d in sequence]))
            for d in sequence:
                d.update(version_status=AMB, _fixed=True)
        elif (
            len(sequence) > 1
            and all(order(d)[1] for d in sequence)
            and len(set(order(d)[1] for d in sequence)) == len(sequence)
        ):
            for d in sequence:
                if not d["_fixed"] and (
                    d != sequence[-1] or not any(x["_fixed"] and x["version_status"] == AMB for x in sequence)
                ):
                    d["version_status"] = CURRENT if d == sequence[-1] else OLD
                    d["version_evidence"].append({"origin": "sequence", "status": d["version_status"]})
        ids = [d["doc_id"] for d in members]
        current = next((d["doc_id"] for d in members if d["version_status"] == CURRENT), None)
        edges = [
            {
                "from": a,
                "to": b,
                "relation": "adjacent"
                if index[b]["version_status"] not in SCOPED
                else "related",
            }
            for a, b in zip(ids, ids[1:])
        ]
        lineages.append(dict(lineage_id=lid, members=ids, current=current, edges=edges))
        for d in docs:
            if d["representative"] in ids:
                rep = index[d["representative"]]
                d.update(
                    lineage_id=lid,
                    version_status=rep["version_status"],
                    replaced_by=current if rep["version_status"] == OLD else None,
                )
    chunks = []
    by_doc = defaultdict(list)
    for d in docs:
        d.pop("_text")
        d.pop("_fixed")
        for c in chunks_for(d, pages.get(d["doc_id"]) or []):
            chunks.append(c)
            if not c["in_references"]:
                by_doc[d["doc_id"]].append(c)
    diffs = []
    for lin in lineages:
        for e in lin["edges"]:
            x, y = e["from"], e["to"]
            if e["relation"] == "adjacent" and by_doc[x] and by_doc[y]:
                diffs.append(
                    dict(lineage_id=lin["lineage_id"], **e, changes=paragraph_diff(by_doc[x], by_doc[y]))
                )
    return dict(
        documents=docs,
        links=links,
        lineages=lineages,
        version_diffs=diffs,
        conflicts=conflicts,
        resolved_conflicts=resolved,
        advisory_issues=advisory,
        ungrounded_rejected=rejected,
        accepted_reviews=accepted,
    ), chunks


def materialize(output, inv, g, mode):
    output = output.resolve()
    root = Path(inv["input_root"]).resolve()
    if output == root or root in output.parents or output in root.parents:
        raise ValueError("overlapping paths")
    with locked(output):
        path = safe(output, "_index/transactions.json")
        operations = {}
        for d in g["documents"]:
            if d["status"] != "ok":
                continue
            did = d["doc_id"]
            operations[did] = dict(
                id=did,
                source=d["path"],
                destination=f"library/{d['version_status']}/{did}{d['extension']}",
                original_mode=d["mode"],
                sha256=d["sha256"],
                state="planned",
            )
        journal = dict(
            input_root=str(root),
            output_root=str(output),
            mode=mode,
            operations=operations,
            plan=signature(operations),
        )
        if path.exists():
            old = load(path)
            if not all(row["state"] == "rolled_back" for row in old["operations"].values()):
                if any(old[k] != journal[k] for k in ("plan", "mode", "input_root", "output_root")):
                    raise ValueError("another active transaction")
                journal = old
        save(path, journal)
        try:
            for row in journal["operations"].values():
                src = safe(root, row["source"])
                dest = safe(output, row["destination"])
                apply_operation(row, src, dest, row["sha256"], mode, journal, path)
        finally:
            write(safe(output, "_audit/operations.jsonl"), lines(journal["operations"].values()))
        write(
            safe(output, "_index/manifest.csv"),
            csv_text(
                journal["operations"].values(),
                ["id", "source", "destination", "sha256", "original_mode", "state"],
            ),
        )
        write(safe(output, "_index/versions.json"), g)
        bib = []
        for d in g["documents"]:
            if d["doc_id"] not in operations:
                continue
            fields = {**d["metadata"], "file": operations[d["doc_id"]]["destination"]}
            bib.append(
                "@misc{"
                + d["doc_id"]
                + ",\n"
                + ",\n".join(
                    ("author" if k == "authors" else k)
                    + "={"
                    + str(v).replace("{", "").replace("}", "")
                    + "}"
                    for k, v in fields.items()
                    if k in ("title", "authors", "year", "doi", "file", "arxiv")
                )
                + "\n}"
            )
        write(safe(output, "_index/library.bib"), "\n".join(bib))
        return journal


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("work", "output", "review-overlay"):
        p.add_argument("--" + k, type=Path)
    for k in ("materialize", "rollback", "verify"):
        p.add_argument("--" + k, action="store_true")
    p.add_argument("--mode", choices=["copy", "move"], default="copy")
    a = p.parse_args()
    w = a.work
    if a.rollback:
        if not a.output or not a.verify:
            p.error("rollback requires --output and --verify")
        output = a.output.resolve()
        with locked(output):
            report = rollback(output, False)
            journal = load(safe(output, "_index/transactions.json"))
            write(safe(output, "_audit/operations.jsonl"), lines(journal["operations"].values()))
            write(safe(output, "_audit/rollback.json"), report)
        print(report)
        return 2 if report["issues"] else 0
    if not w:
        p.error("need --work")
    inv = load(w / "vault_inventory.json")
    if a.review_overlay:
        write(w / "overlay.json", load(a.review_overlay))
    elif not a.materialize or not (w / "overlay.json").exists():
        write(w / "overlay.json", {})
    g, chunks = build(inv, load(w / "pages.json"), load(w / "overlay.json"))
    write(w / "version_graph.json", g)
    write(w / "chunks.jsonl", lines(chunks))
    summarize(w, inv, g["documents"])
    TraceLogger(w).log("version_and_diff", g, signature(inv), vars(a))
    if a.materialize:
        if not a.output:
            p.error("need --output")
        journal = materialize(a.output.resolve(), inv, g, a.mode)
        TraceLogger(w).log("materialize", journal, signature(g), vars(a))
    print(len(g["lineages"]), "lineages", len(g["version_diffs"]), "diffs", len(g["conflicts"]), "conflicts")
    return 2 if g["ungrounded_rejected"] else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError) as exc:
        print(str(exc))
        raise SystemExit(2)
