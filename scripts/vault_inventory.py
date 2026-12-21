"""Read a local vault without following symlinks."""

import argparse
import re
import stat
from pathlib import Path

from harness_core.bounded_io import compile_final_reply_brief, now_utc_iso
from common import (
    ROOT,
    TraceLogger,
    build_partial_result,
    arr,
    digest,
    discover_output_contract,
    effective_object_schemas,
    properties,
    extract_pdf,
    hashfile,
    lines,
    load,
    obj,
    parse_structured_doc,
    resolve_spec,
    select_object_variant,
    split_into_chunks,
    string,
    write,
)

TAX = load(ROOT / "config/taxonomy_and_aliases.yaml")
DECLARED_PATH = re.compile(
    r"[^\s:]+\.(?:pdf|md|markdown|txt|csv|tsv|jsonl?|bib|ris|enw|nbib|docx|ya?ml|html?|xml|tex)", re.I
)
SKIP = {
    "rubric",
    "criteria",
    "weights",
    "output_contract",
    "examples",
    "example",
    "schema",
    "description",
    "expected",
    "answer",
    "answers",
    "gold",
    "scoring",
    "evaluation",
    "sample_outputs",
}
QKEY = {
    "questions",
    "question_list",
    "queries",
    "search_queries",
    "questions_to_answer",
    "qa_pairs",
    "qa_questions",
    "searches",
    "research_questions",
    "问题",
    "问题列表",
    "待回答问题",
}
DKEY = {
    "documents",
    "files",
    "declared",
    "entries",
    "materials",
    "library",
    "sources",
    "attachments",
    "declared_files",
    "file_list",
    "resources",
    "文档",
    "文件",
}


def extract_case(case, task=""):
    qs = []
    declared = []
    seen = set()

    def add(q, key=""):
        q = string(q)
        if q and q not in seen:
            seen.add(q)
            used = {x["id"] for x in qs}
            n = len(qs) + 1
            ident = str(key or "Q" + str(n))
            while ident in used:
                ident = "Q" + str(n)
                n += 1
            qs.append({"id": ident, "question": q})

    def visit(v, mode="", key=""):
        if isinstance(v, list):
            for x in v:
                visit(x, mode)
        elif isinstance(v, dict):
            q = (
                v.get("question")
                or v.get("query")
                or (v.get("text") or v.get("prompt") if mode == "q" else "")
            )
            if string(q) and (mode == "q" or "question" in v or "query" in v):
                add(q, v.get("id") or v.get("question_id") or v.get("qid") or key)
            file = v.get("path") or v.get("file") or v.get("filename") or v.get("relative_path")
            if (mode == "d" and string(file) and "://" not in file and Path(file).suffix
                    and not re.fullmatch(r"v?\d+(?:\.\d+)+", file, re.I)):
                declared.append(file)
            for k, x in v.items():
                tag = k.lower()
                if tag in SKIP or tag.startswith(
                    ("rubric", "criteria", "example", "schema", "output_contract")
                ):
                    continue
                if tag in QKEY:
                    visit(x, "q")
                elif tag in DKEY:
                    visit(x, mode if mode == "q" and tag == "entries" else "d")
                elif isinstance(x, (dict, list)):
                    if not q or tag in ("items", "entries", "children"):
                        visit(x, mode, k)
                elif mode == "q" and not q and re.fullmatch(r"(?:q|question)?[-_]?\d+", tag):
                    add(x, k)
        elif mode == "q":
            add(v)
        elif mode == "d" and string(v) and DECLARED_PATH.fullmatch(v):
            declared.append(v)

    visit(case)
    for m in re.finditer(r"(?m)^\s*(?:[-*]\s*)?(?:Q|问题)?(\d+)[.)、:：]\s*(.+[?？])\s*$", task):
        add(m[2], "Q" + m[1])
    return qs, sorted(set(declared))


def scan(root, controls, exclude, start_dir=None):
    files = []
    dirs = []
    blocks = []
    notes = []

    def walk(path):
        rel = path.relative_to(root).as_posix()
        if rel != "." and rel in exclude:
            notes.append("excluded:" + rel)
            return
        if path in controls:
            return
        try:
            info = path.lstat()
        except OSError:
            blocks.append("stat_failed:" + rel)
            return
        m = info.st_mode
        base = dict(path=rel, mode=oct(stat.S_IMODE(m)), depth=len(Path(rel).parts))
        if stat.S_ISDIR(m):
            entry = dict(**base, status="ok")
            dirs.append(entry)
            try:
                if not (m & 0o444 and m & 0o111):
                    raise PermissionError()
                children = sorted(path.iterdir())
            except OSError:
                entry["status"] = "directory_unreadable"
                blocks.append("directory_unreadable:" + rel)
                return
            for child in children:
                walk(child)
            return
        if path in controls:
            return
        ext = path.suffix.lower()
        row = dict(**base, size=info.st_size, extension=ext, role="fixture", sha256="", status="ok")
        files.append(row)
        if stat.S_ISLNK(m):
            row["status"] = "skipped_symlink"
        elif not stat.S_ISREG(m):
            row["status"] = "skipped_special_file"
        elif not m & 0o444:
            row["status"] = "file_unreadable"
        else:
            try:
                row["sha256"] = hashfile(path)
            except OSError:
                row["status"] = "file_unreadable"
            if row["sha256"] and (
                path.name in {".DS_" + "Store", "Thumbs.db"}
                or ext in (".png", ".jpeg", ".jpg", ".gif", ".ico")
            ):
                row["status"] = "skipped_os_noise"
        if row["status"] != "ok":
            (notes if row["status"] == "skipped_os_noise" else blocks).append(row["status"] + ":" + rel)

    walk(start_dir or root)
    return files, dirs, blocks, notes


def header(meta, ls):
    data = {}
    evidence = []
    for line in ls[:40]:
        if re.fullmatch(
            r"[#\s\d.IVX-]*(?:References|Bibliography|Works Cited|参考文献)[:：]?\s*", line, re.I
        ):
            break
        m = re.match(
            r"^\s*[#* ]*(Title|Authors?|Year|Published online|Published(?: Date)?|Publication Date|Indexed(?: Date)?|Version|DOI|arXiv|PMID|PMCID|ISSN|ISBN|Affiliation|Funding|Grant|Competing Interests|Conflicts?|Limitations|Gaps|Status|Type|标题|作者|年份|出版日期|索引日期|机构|基金|利益冲突|缺口|版本|状态)\s*[:：]\s*[* ]*(.+?)\s*$",
            line,
            re.I,
        )
        if m:
            key = m[1].lower()
            key = {
                "author": "authors",
                "published online": "year",
                "published": "published_date",
                "published date": "published_date",
                "publication date": "published_date",
                "出版日期": "published_date",
                "indexed": "indexed_date",
                "indexed date": "indexed_date",
                "索引日期": "indexed_date",
                "grant": "funding",
                "基金": "funding",
                "conflict": "competing_interests",
                "conflicts": "competing_interests",
                "利益冲突": "competing_interests",
                "机构": "affiliation",
                "limitations": "gaps",
                "缺口": "gaps",
                "标题": "title",
                "作者": "authors",
                "年份": "year",
                "版本": "version",
                "状态": "status",
            }.get(key, key)
            value = m[2].strip(" *")
            if key == "year":
                value = value[:4]
            evidence.append(dict(field=key, value=value, excerpt=line))
            data.setdefault(key, value)
            if key == "published_date" and "year" not in data and re.match(r"\d{4}", value):
                data.setdefault("year", value[:4])
    for k, v in obj(meta).items():
        if k == "csl_json":
            continue
        key = "authors" if k == "author" else k.lower()
        if isinstance(v, (str, int, float, list, dict)) and v:
            if key == "year":
                v = str(v).strip()[:4]
            if key in ("year", "version", "type", "status"):
                evidence.append(dict(field=key, value=str(v), excerpt="metadata." + k))
            data.setdefault(key, v)
    return data, evidence


def admin_rows(ls, records, named=False):
    labels = {v: k for k, vs in TAX["columns"].items() for v in vs}
    rows = []
    cols = []
    title = next((s.strip(" #*\t") for s in ls if s.strip()), "")
    named = named or bool(re.fullmatch(
        r"(?:admin(?:istrative)?[ _-]+)?(?:version[ _-]+(?:notes|map|history|register)|alias(?:es| map)?|"
        r"版本说明|版本表|别名表|归档说明)", title, re.I
    ))

    def accept(record, i):
        explicit = named or any(string(k).lower() == "version_status" for k in obj(record))
        record = {
            labels[string(k).lower()]: str(v).strip(" \x60")
            for k, v in obj(record).items()
            if string(k).lower() in labels and v
        }
        if record.get("file") and len(record) > 1 and (
            explicit or "alias" in record or "version" in record or {"family", "status"} <= record.keys()
        ):
            rows.append(dict(record, line=i))

    for i, line in enumerate(ls, 1):
        if "|" not in line:
            cols = []
            continue
        parts = [s.strip(" *") for s in line.strip().strip("|").split("|")]
        if "file" in [labels.get(k.lower()) for k in parts]:
            cols = parts
        elif cols and not re.fullmatch(r"[: -]+", parts[0]):
            accept(dict(zip(cols, parts)), i)
    for i, record in enumerate(records, 2):
        accept(record, i)
    return rows


def role(path):
    ext = path.suffix.lower()
    if ext in TAX["bibliography"]:
        return "bibliography"
    if ext in (".csv", ".tsv", ".md", ".txt", ".json", ".yaml", ".yml") and re.search(
        TAX["administrative"], path.stem, re.I
    ):
        return "administrative_note"
    if ext in (".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml"):
        return "data_table"
    return "research_doc"


def chunks_for(d, pages):
    return split_into_chunks(
        d["doc_id"],
        d["version_id"],
        d["version_status"],
        pages,
        d["extension"] in (".csv", ".tsv", ".jsonl", ".docx"),
    )


def skeleton_answers(qs):
    answers = []
    for n, q in enumerate(qs, 1):
        answers.append(
            dict(
                question_id=q["id"],
                question=q["question"],
                answer_status="insufficient_evidence",
                uncertainty_level="L3_blocked_insufficient",
                confidence="none",
                actionable_boundary=dict(
                    can_proceed="",
                    needs_confirmation="",
                    scope_limitations="当前仅为 Step 1 骨架，尚未完成逐句证据核验。",
                    missing_or_blocked_materials=["完成原文检索与逐句引句核验"],
                ),
                statements=[
                    dict(
                        id="S" + str(n),
                        text="当前索引尚未完成逐句核验，暂不能形成可执行结论。",
                        epistemic_type="unknown",
                        version_validity="unknown",
                        confidence="none",
                        version_note="",
                        citations=[],
                    )
                ],
            )
        )
    return answers


def pad_contract_answers(schema, base, notes):
    answers = list(base.get("answers") or [])
    variant = select_object_variant(schema, base)
    spec = obj(variant.get("properties")).get("answers")
    if spec is None:
        return answers
    try:
        spec = obj(resolve_spec(spec, schema))
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        return answers
    minimum = spec.get("minItems")
    if (
        not isinstance(minimum, int)
        or isinstance(minimum, bool)
        or not 0 < minimum <= 64
        or len(answers) >= minimum
    ):
        return answers
    used_ids = {a.get("question_id") for a in answers}
    used_stmt = {s.get("id") for a in answers for s in a.get("statements", [])}
    padded = list(answers)
    index = 0
    while len(padded) < minimum:
        index += 1
        qid = "PENDING_" + str(index)
        while qid in used_ids:
            index += 1
            qid = "PENDING_" + str(index)
        sid = "S_PENDING_" + str(index)
        while sid in used_stmt:
            sid = sid + "_"
        used_ids.add(qid)
        used_stmt.add(sid)
        padded.append(
            dict(
                question_id=qid,
                question="契约要求 answers 至少 " + str(minimum) + " 项；本项仅为 Step 1 契约占位，不对应真实问题。",
                answer_status="insufficient_evidence",
                uncertainty_level="L3_blocked_insufficient",
                confidence="none",
                actionable_boundary=dict(
                    can_proceed="",
                    needs_confirmation="",
                    scope_limitations="仅作 Step 1 契约 minItems 占位，不代表真实待答问题；Step 5/6 将按真实问题重写。",
                    missing_or_blocked_materials=["pending_contract_min_items"],
                ),
                statements=[
                    dict(
                        id=sid,
                        text="契约占位项：无对应真实问题与证据，不得作为结论采用。",
                        epistemic_type="unknown",
                        version_validity="unknown",
                        confidence="none",
                        version_note="",
                        citations=[],
                    )
                ],
            )
        )
    if "pending_contract_min_items" not in notes:
        notes.append("pending_contract_min_items")
    return padded


def summarize(w, inv, docs):
    body = [
        "# Library · " + str(inv["case_id"]),
        "范围 " + str(inv["input_root"]),
        "## 文件 / 版本 / 读取方式",
    ]
    for d in docs:
        body.append(
            " | ".join(
                str(d[k])
                for k in ("doc_id", "path", "version_id", "version_status", "status", "mode", "extractor")
            )
            + " | "
            + str(d["metadata"].get("title") or "")[:100]
        )
    body += ["## 范围边界", *inv["blocking_issues"], *inv["advisory_issues"], "## 待答问题"]
    body.extend(q["id"] + " " + q["question"] for q in inv["questions"])
    write(w / "library_digest.md", "\n".join(body) + "\n")


def inventory(a):
    root = a.input.absolute()
    w = a.work.resolve()
    o = a.output.resolve()
    roots = [root.resolve(), w, o]
    if root.is_symlink() or len(set(roots)) != 3 or any(x in y.parents for x in roots for y in roots):
        raise ValueError("use disjoint directories")
    case = a.case.absolute()
    task = a.task.absolute() if a.task else None
    if case.is_symlink() or (task and task.is_symlink()):
        raise ValueError("symlink control")
    data = obj(load(case))
    cid = data.get("case_id") or data.get("id") or root.name
    schema = discover_output_contract(data)
    qs, declared = extract_case(data, task.read_text("utf-8-sig") if task else "")
    skeleton = skeleton_answers(qs)
    bootstrap_notes = []
    early = dict(
        case_id=cid,
        status="partial",
        summary=dict(
            files=0,
            questions=dict(expected=len(qs), matched=0),
            claims=0,
            citations=0,
            stage="pending_inventory",
        ),
        answers=skeleton,
        sources=[],
        uncertainty=dict(blocking_issues=["pending inventory"]),
        change_records=[dict(action="pending_inventory")],
    )
    early["answers"] = pad_contract_answers(schema, early, bootstrap_notes)
    partial, boot_errors = build_partial_result(schema, early, bootstrap_notes)
    write(o / "result.json", partial)
    write(
        w / "bootstrap_validation.json",
        dict(stage="pending_inventory", errors=boot_errors, notes=bootstrap_notes),
    )
    notes = []
    controls = {case, root / "case.json", root / "task.md", task}
    declared_set = set(declared)
    for cname in (
        "rubric.json", "scoring.json", "answer_key.json", "gold.json",
        "expected_output.json", "eval_config.json", "grader.json", "expected_outputs", "rubric", "grading",
        *arr(data.get("control_files")), *arr(data.get("excluded_controls")),
    ):
        if isinstance(cname, str) and cname and cname not in declared_set:
            controls.add(root / cname)
            if case.parent != root:
                controls.add(case.parent / cname)
    for mkey in ("materials_dir", "corpus_dir", "corpus_root", "docs_dir"):
        mval = data.get(mkey) or obj(data.get("request")).get(mkey)
        if isinstance(mval, str) and mval.strip() and a.input.resolve() == case.parent.resolve():
            cand = (case.parent / mval.strip()).resolve()
            if cand.is_dir() and root.resolve() in cand.parents:
                notes.append("materials_dir:" + cand.relative_to(root.resolve()).as_posix())
                root = cand
                break
    norm_ex = []
    for raw_ex in a.exclude:
        ep = Path(raw_ex)
        try:
            if ep.is_absolute():
                norm_ex.append(ep.resolve().relative_to(root.resolve()).as_posix())
                continue
        except ValueError:
            pass
        norm_ex.append(ep.as_posix().lstrip("./") or ".")
    exclude = sorted(set(norm_ex))
    files, dirs, blocks, notes2 = scan(root, controls, exclude)
    notes = notes + notes2
    if not qs:
        notes.append("no_questions_extracted")
    inv = dict(
        case_id=cid,
        case_path=str(case),
        case_sha256=hashfile(case),
        task_path=str(task or ""),
        task_sha256=hashfile(task) if task else "",
        input_root=str(root),
        controls=sorted(str(p) for p in controls if p),
        exclude=exclude,
        stdlib_only=a.stdlib_only,
        documents=files,
        directories=dirs,
        questions=qs,
        declared=declared,
        blocking_issues=blocks,
        advisory_issues=notes,
        admin_rows=[],
        bibliography=[],
    )
    if not files:
        blocks.append("no_files")
    chunks = []
    page_index = {}
    names = set()
    for i, d in enumerate(files, 1):
        path = root / d["path"]
        did = f"D{i:02d}-" + digest(d["path"].encode())[:8]
        d.update(
            doc_id=did,
            version_id="unversioned",
            version_status="ambiguous_version",
            metadata={},
            header_evidence=[],
            extractor="none",
            issues=[],
        )
        if path.name in names:
            notes.append("same_basename:" + d["path"])
        names.add(path.name)
        if d["status"] != "ok":
            continue
        d["role"] = role(path)
        try:
            raw = path.read_bytes()
            if digest(raw) != d["sha256"]:
                raise ValueError("source changed")
            pdf = d["extension"] == ".pdf" or b"%PDF-" in raw[:1024]
            parsed = extract_pdf(path, a.stdlib_only) if pdf else parse_structured_doc(path, raw)
            pages = parsed["pages"]
            ls = pages[0][1] if pages else []
            for k in ("status", "extractor", "issues", "encrypted", "attempts", "two_column_pages"):
                if k in parsed:
                    d[k] = parsed[k]
            if pdf:
                d["role"] = "research_doc"
            elif parsed["metadata"].get("csl_json"):
                d["role"] = "bibliography"
            d["metadata"], d["header_evidence"] = header(parsed["metadata"], ls)
            if d["role"] == "bibliography":
                inv["bibliography"].extend(dict(r, source=did) for r in parsed["records"])
            elif not pdf and d["extension"] in (".csv", ".tsv", ".md", ".txt", ".json", ".yaml", ".yml"):
                rows = admin_rows(ls, parsed["records"], d["role"] == "administrative_note")
                if rows:
                    d["role"] = "administrative_note"
                    inv["admin_rows"].extend(dict(r, source=did) for r in rows)
            if d["status"] == "ok":
                page_index[did] = pages
                chunks.extend(chunks_for(d, pages))
            for issue in d["issues"]:
                notes.append(d["path"] + ":" + issue)
        except Exception as e:
            d.update(status="parse_failed", issues=[str(e)])
        if d["status"] != "ok":
            blocks.append(d["status"] + ":" + d["path"])
    if not any(d["status"] == "ok" for d in files):
        blocks.append("no_readable_files")
    for name in declared:
        norm_name = Path(name).as_posix().lstrip("./")
        if any(
            ex != "."
            and (norm_name == ex or norm_name.startswith(ex.rstrip("/") + "/") or Path(norm_name).name == ex)
            for ex in exclude
        ):
            notes.append("excluded_declared:" + name)
        elif not any(d["path"] == name or Path(d["path"]).name == name for d in files):
            blocks.append("declared_missing:" + name)
    hashes = {}
    for d in files:
        if d["sha256"]:
            hashes.setdefault(d["sha256"], []).append(d["doc_id"])
    inv["inventory_6_dimensions"] = dict(
        file_types=sorted(set(d["extension"] for d in files)),
        metadata={d["doc_id"]: d["metadata"] for d in files},
        directory_tree=dirs,
        duplicates=[ids for ids in hashes.values() if len(ids) > 1],
        version_differences={d["doc_id"]: d["header_evidence"] for d in files},
        permissions_and_sources=[
            {k: d[k] for k in ("doc_id", "mode", "path", "sha256", "status")} for d in files
        ],
    )
    for row in inv["admin_rows"] + inv["bibliography"]:
        paths = row.get("attachments") or [row.get("file")]
        row["matched_doc_ids"] = []
        for path in paths:
            if not string(path):
                continue
            matches = [d for d in files if d["path"] == path or path.endswith("/" + d["path"])]
            if not matches:
                matches = [d for d in files if Path(d["path"]).name == Path(path).name]
            if len(matches) == 1:
                row["matched_doc_ids"].append(matches[0]["doc_id"])
            else:
                notes.append("unresolved_attachment:" + path)
    write(w / "pages.json", page_index)
    inv["pages_sha256"] = hashfile(w / "pages.json")
    write(w / "vault_inventory.json", inv)
    write(w / "chunks.json", chunks)
    summarize(w, inv, files)
    write(w / "extracted_questions.json", qs)
    write(w / "qa_draft_skeleton.json", {"answers": skeleton})
    write(w / "custom_questions_template.json", [])
    write(w / "review_overlay_skeleton.json", {"overrides": []})
    final_base = dict(
        case_id=cid,
        status="partial",
        summary=dict(
            files=len(files),
            questions=dict(expected=len(qs), matched=0),
            claims=0,
            citations=0,
            stage="inventory",
        ),
        answers=skeleton,
        sources=[],
        uncertainty=dict(blocking_issues=blocks + ["pending audit"], advisory_issues=notes),
        change_records=[
            dict(
                action="inventory",
                case_sha256=inv["case_sha256"],
                files=len(files),
                questions=len(qs),
            )
        ],
    )
    schema_props = properties(schema) if isinstance(schema, dict) else {}
    schema_reqs = set()
    if isinstance(schema, dict):
        for v in effective_object_schemas(schema):
            schema_reqs.update(arr(v.get("required")))
    if "library_manifest" in schema_props or "library_manifest" in schema_reqs:
        final_base["library_manifest"] = (
            [
                {k: d[k] for k in ("doc_id", "path", "version_id", "version_status", "status") if k in d}
                for d in files[:20]
            ]
            if len(files) > 20
            else files
        )
    final_base["answers"] = pad_contract_answers(schema, final_base, bootstrap_notes)
    partial, boot_errors = build_partial_result(schema, final_base, bootstrap_notes)
    write(o / "result.json", partial)
    write(
        w / "bootstrap_validation.json",
        dict(stage="inventory", errors=boot_errors, notes=bootstrap_notes),
    )
    write(
        w / "partial_diagnostics.json",
        dict(
            case_id=cid,
            status="partial",
            internal_status="partial",
            stage="inventory",
            blocking_issues=blocks + ["pending audit"],
            advisory_issues=notes,
            uncomputed_required_fields=["qa_audit", "gate_report"],
            updated_at=now_utc_iso(),
        ),
    )
    write(
        o / "final_reply_brief.md",
        compile_final_reply_brief(
            status="partial",
            deliverables=["result.json"],
            findings=[f"已完成 {len(files)} 项资料盘点与 {len(qs)} 题骨架生成，待核验与编译。"],
            warnings_or_gaps=blocks or notes or ["待完成 qa_auditor 与 consistency_auditor。"],
            next_cmd="python3 -B \"$S/scripts/skill_runner.py\" plan --work \"$W\" --emit-skeleton",
            max_tokens=400,
            max_chars=880,
        ),
    )
    TraceLogger(w).log("vault_inventory", inv, inv["case_sha256"], vars(a))
    print(len(files), "files", len(qs), "questions", blocks)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("input", "case", "work", "output", "task"):
        p.add_argument("--" + key, type=Path, required=key != "task")
    p.add_argument("--stdlib-only", action="store_true")
    p.add_argument("--exclude", nargs="*", default=[])
    inventory(p.parse_args())
