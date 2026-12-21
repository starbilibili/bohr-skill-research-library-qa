"""Render a reviewable candidate, preserving the complete payload while gates run."""

import argparse
import copy
from pathlib import Path

from common import (
    TraceLogger,
    _resolve_safe,
    _serialize_json,
    arr,
    compact,
    csv_text,
    discover_output_contract,
    downgrade_result,
    field,
    hashfile,
    load,
    obj,
    parse_json_arg,
    project_to_contract,
    prune_to_schema,
    readlines,
    select_object_variant,
    string,
    unique,
    validate_against_contract,
    write,
)
from harness_core.bounded_io import compile_final_reply_brief, fmt_scalar
from qa_auditor import cell, statement_line

MANIFEST = "doc_id path role extension depth size mode sha256 status extractor metadata version_id version_status lineage_id representative aliases version_evidence replaced_by bibliography issues".split()
EVIDENCE = "question_id statement_id path sha256 doc_id version_id version_status page section paragraph line_start line_end anchor quote".split()
RESULT_HARD_BYTES = 72000
RESULT_TARGET_BYTES = 68000
EXTRA_REDUNDANT_KEYS = (
    "version_graph",
    "documents",
    "files",
    "manifest",
    "inventory",
    "qa_answers",
    "questions",
    "evidence",
    "citations",
    "claims",
    "conflicts",
    "main_result",
    "result",
    "exceptions",
)
STRUCTURAL_KEYS = (
    "library_manifest",
    "inventory_6_dimensions",
    "version_diffs",
    "lineages",
    "links",
    "version_graph",
    "documents",
    "files",
    "manifest",
    "inventory",
)


def csvs(g, audit):
    return {
        "evidence_citations.csv": csv_text(audit["citations"], EVIDENCE),
        "library_manifest.csv": csv_text(g["documents"], MANIFEST),
    }


downgrade = downgrade_result


def _utf8_size(value, compact=False):
    return len(_serialize_json(value, compact=compact).encode("utf-8"))


def _truncate_str(text, max_len, min_len=0):
    s = str(text or "")
    cap = max(max_len, min_len)
    if len(s) <= cap:
        return s
    if cap <= 3:
        return s[:cap]
    return s[: cap - 3] + "..."


def _min_int_constraint(spec, key):
    val = obj(spec).get(key)
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return val
    return 0


def _slim_dict_item(d, preferred_keys, item_spec, root, max_str=120):
    if not isinstance(d, dict):
        return d
    spec = obj(_resolve_safe(item_spec, root)) if item_spec else {}
    props = obj(spec.get("properties"))
    req = list(arr(spec.get("required")))
    slim = {}
    for k in list(preferred_keys) + [rk for rk in req if rk not in preferred_keys]:
        if k not in d:
            continue
        val = d[k]
        sub_spec = obj(_resolve_safe(props.get(k), root)) if k in props else {}
        min_l = _min_int_constraint(sub_spec, "minLength")
        if isinstance(val, str) and k in ("quote", "snippet", "text", "version_note"):
            slim[k] = _truncate_str(val, max_str, min_l)
        else:
            slim[k] = copy.deepcopy(val)
    if item_spec is not None and item_spec != {}:
        return prune_to_schema(slim, item_spec, root)
    return slim


def _compact_structural_list(items, prop_spec, root, key, cap=None, max_str=100):
    spec = obj(_resolve_safe(prop_spec, root)) if prop_spec else {}
    item_spec = spec.get("items")
    min_items = _min_int_constraint(spec, "minItems")
    if key in ("library_manifest", "documents", "files", "manifest"):
        pref = ("doc_id", "path", "version_id", "version_status", "status")
        ordered = sorted(
            items,
            key=lambda d: (
                0 if obj(d).get("issues") else 1,
                0 if obj(d).get("version_status") == "current_effective" else 1,
            ),
        )
        slimmed = [_slim_dict_item(d, pref, item_spec, root, max_str=max_str) for d in ordered]
    elif key == "lineages":
        pref = ("lineage_id", "representative", "members")
        slimmed = []
        for lin in items:
            if isinstance(lin, dict):
                copy_lin = dict(lin)
                if isinstance(copy_lin.get("members"), list):
                    copy_lin["members"] = copy_lin["members"][:3]
                slimmed.append(_slim_dict_item(copy_lin, pref, item_spec, root, max_str=max_str))
            else:
                slimmed.append(lin)
    elif key == "version_diffs":
        pref = ("lineage_id", "from", "to", "relation", "changes")
        slimmed = []
        for diff in items:
            if isinstance(diff, dict):
                copy_diff = dict(diff)
                changes = [
                    c
                    for c in arr(copy_diff.get("changes"))
                    if obj(c).get("numeric_changed")
                    or obj(c).get("negation_changed")
                    or obj(c).get("threshold_changed")
                    or obj(c).get("kind") != "unchanged"
                ]
                copy_diff["changes"] = [
                    {
                        **obj(c),
                        "before": {
                            **obj(obj(c).get("before")),
                            "snippet": _truncate_str(obj(obj(c).get("before")).get("snippet"), max_str),
                        },
                        "after": {
                            **obj(obj(c).get("after")),
                            "snippet": _truncate_str(obj(obj(c).get("after")).get("snippet"), max_str),
                        },
                    }
                    for c in changes[:5]
                ]
                slimmed.append(_slim_dict_item(copy_diff, pref, item_spec, root, max_str=max_str))
            else:
                slimmed.append(diff)
    elif key == "links":
        slimmed = [_slim_dict_item(x, ("source", "target", "kind"), item_spec, root, max_str=max_str) for x in items]
    else:
        slimmed = list(items)
    if cap is not None:
        slimmed = slimmed[: max(min_items, cap)]
    return slimmed


def _compact_structural_dict(val, prop_spec, root):
    if not isinstance(val, dict):
        return val
    out = copy.deepcopy(val)
    if "permissions_and_sources" in out or "version_differences" in out:
        if isinstance(out.get("metadata"), dict):
            keys = list(out["metadata"])[:5]
            out["metadata"] = {k: out["metadata"][k] for k in keys}
        if isinstance(out.get("directory_tree"), list):
            out["directory_tree"] = out["directory_tree"][:10]
        if isinstance(out.get("duplicates"), list):
            out["duplicates"] = out["duplicates"][:10]
        if isinstance(out.get("version_differences"), list):
            out["version_differences"] = []
        if isinstance(out.get("permissions_and_sources"), list):
            out["permissions_and_sources"] = [
                {k: row[k] for k in ("doc_id", "path", "status") if isinstance(row, dict) and k in row}
                for row in out["permissions_and_sources"][:5]
            ]
        out["offloaded_ref"] = "_index/library_full.json"
    elif "documents" in out:
        out = {
            "documents_count": len(arr(out.get("documents"))),
            "lineages_count": len(arr(out.get("lineages"))),
            "conflicts": arr(out.get("conflicts"))[:10],
            "offloaded_ref": "_index/library_full.json",
        }
    return prune_to_schema(out, prop_spec, root) if prop_spec else out


def _annotate_change_records(out, note_suffix, is_valid):
    recs = out.get("change_records")
    if not (isinstance(recs, list) and recs and isinstance(recs[0], dict) and "notes" in recs[0]):
        return
    trial = copy.deepcopy(out)
    cur = str(trial["change_records"][0].get("notes") or "")
    if note_suffix in cur:
        return
    trial["change_records"][0]["notes"] = (cur + "; " + note_suffix).lstrip("; ")
    if _utf8_size(trial) <= RESULT_HARD_BYTES and is_valid(trial):
        out["change_records"] = trial["change_records"]


def _referenced_source_keys(out):
    refs = set()
    for ans in arr(out.get("answers")):
        if not isinstance(ans, dict):
            continue
        for st in arr(ans.get("statements")):
            if not isinstance(st, dict):
                continue
            sid = str(st.get("id") or "")
            for cit in arr(st.get("citations")):
                if isinstance(cit, dict):
                    refs.add((str(cit.get("doc_id") or ""), str(cit.get("anchor") or ""), sid))
                    refs.add((str(cit.get("doc_id") or ""), "", ""))
    return refs


def _enforce_result_budget(result, schema, g, inv, inv_6d, output_dir, notes):
    initial_bytes = _utf8_size(result, compact=False)
    compact_bytes = _utf8_size(result, compact=True)
    write_library_index = len(g["documents"]) > 20 or initial_bytes > RESULT_HARD_BYTES
    if output_dir is not None and write_library_index:
        write(
            output_dir / "_index" / "library_full.json",
            dict(
                case_id=inv["case_id"],
                documents=g["documents"],
                lineages=g["lineages"],
                version_diffs=g["version_diffs"],
                links=g["links"],
                inventory_6_dimensions=inv_6d,
            ),
        )
    if initial_bytes <= RESULT_HARD_BYTES:
        if write_library_index:
            base_errs = len(validate_against_contract(result, schema, []))
            _annotate_change_records(
                result,
                "full library index in _index/library_full.json",
                lambda c: len(validate_against_contract(c, schema, [])) <= base_errs,
            )
        return result, False, [], False

    if compact_bytes <= RESULT_HARD_BYTES:
        base_errs = len(validate_against_contract(result, schema, []))
        if write_library_index:
            _annotate_change_records(
                result,
                "compact JSON lossless passthrough; full library index in _index/library_full.json",
                lambda c: _utf8_size(c, compact=True) <= RESULT_HARD_BYTES and len(validate_against_contract(c, schema, [])) <= base_errs,
            )
        notes.append("compact_json_lossless")
        return result, False, [], True

    if output_dir is not None:
        write(output_dir / "_index" / "result_full.json", result)

    out = copy.deepcopy(result)
    compacted_fields = []
    base_errs = len(validate_against_contract(out, schema, []))

    def is_valid(cand):
        return len(validate_against_contract(cand, schema, [])) <= base_errs

    variant = select_object_variant(schema, out) if isinstance(schema, dict) else {}
    vprops = obj(variant.get("properties"))
    req_keys = set(arr(variant.get("required")))

    def prop_spec(k):
        return _resolve_safe(vprops[k], schema) if k in vprops else {}

    # Phase 1: drop non-required redundant extra keys
    for k in EXTRA_REDUNDANT_KEYS:
        if _utf8_size(out) <= RESULT_TARGET_BYTES:
            break
        if k in out and k not in req_keys:
            trial = copy.deepcopy(out)
            trial.pop(k, None)
            if is_valid(trial):
                out = trial
                notes.append("offloaded_key:" + k)

    # Phase 2a: compact or drop non-required structural keys
    for k in STRUCTURAL_KEYS:
        if _utf8_size(out) <= RESULT_TARGET_BYTES:
            break
        if k in out and k not in req_keys:
            ps = prop_spec(k)
            if isinstance(out[k], list):
                trial = copy.deepcopy(out)
                trial[k] = _compact_structural_list(trial[k], ps, schema, k, cap=5, max_str=80)
                if _utf8_size(trial) < _utf8_size(out) and is_valid(trial):
                    out = trial
                    notes.append("compacted_key:" + k)
                if _utf8_size(out) > RESULT_TARGET_BYTES:
                    trial = copy.deepcopy(out)
                    trial.pop(k, None)
                    if is_valid(trial):
                        out = trial
                        notes.append("offloaded_key:" + k)
            elif isinstance(out[k], dict):
                trial = copy.deepcopy(out)
                trial[k] = _compact_structural_dict(trial[k], ps, schema)
                if _utf8_size(trial) < _utf8_size(out) and is_valid(trial):
                    out = trial
                    notes.append("compacted_key:" + k)
                if _utf8_size(out) > RESULT_TARGET_BYTES:
                    trial = copy.deepcopy(out)
                    trial.pop(k, None)
                    if is_valid(trial):
                        out = trial
                        notes.append("offloaded_key:" + k)

    # Phase 2b: compact required structural keys while keeping schema validity
    for k in STRUCTURAL_KEYS:
        if _utf8_size(out) <= RESULT_TARGET_BYTES:
            break
        if k in out and k in req_keys:
            ps = prop_spec(k)
            if isinstance(out[k], list):
                trial = copy.deepcopy(out)
                trial[k] = _compact_structural_list(trial[k], ps, schema, k, cap=None, max_str=80)
                if _utf8_size(trial) < _utf8_size(out) and is_valid(trial):
                    out = trial
                    notes.append("compacted_key:" + k)
                for cap in (20, 10, 5, 1):
                    if _utf8_size(out) <= RESULT_TARGET_BYTES:
                        break
                    trial = copy.deepcopy(out)
                    trial[k] = _compact_structural_list(trial[k], ps, schema, k, cap=cap, max_str=60)
                    if _utf8_size(trial) < _utf8_size(out) and is_valid(trial):
                        out = trial
            elif isinstance(out[k], dict):
                trial = copy.deepcopy(out)
                trial[k] = _compact_structural_dict(trial[k], ps, schema)
                if _utf8_size(trial) < _utf8_size(out) and is_valid(trial):
                    out = trial
                    notes.append("compacted_key:" + k)

    # Phase 3a: drop any remaining non-required keys outside the core payload
    core_keys = {"case_id", "status", "summary", "answers", "sources", "uncertainty", "change_records"}
    for k in list(out):
        if _utf8_size(out) <= RESULT_TARGET_BYTES:
            break
        if k not in req_keys and k not in core_keys:
            trial = copy.deepcopy(out)
            trial.pop(k, None)
            if is_valid(trial):
                out = trial
                notes.append("offloaded_key:" + k)

    # Phase 3b: compact sources if still over budget (preserving cross-record refs & never zeroing non-empty arrays)
    if _utf8_size(out, compact=True) > RESULT_TARGET_BYTES and isinstance(out.get("sources"), list) and out["sources"]:
        sp = prop_spec("sources")
        i_spec = obj(sp).get("items")
        m_items = max(_min_int_constraint(sp, "minItems"), 1)
        pref = ("question_id", "statement_id", "doc_id", "version_id", "path", "page", "paragraph", "anchor", "quote")
        refs = _referenced_source_keys(out)
        ordered_sources = sorted(
            out["sources"],
            key=lambda s: (
                0 if isinstance(s, dict) and (str(s.get("doc_id") or ""), str(s.get("anchor") or ""), str(s.get("statement_id") or "")) in refs else
                1 if isinstance(s, dict) and (str(s.get("doc_id") or ""), "", "") in refs else 2
            ),
        )
        trial = copy.deepcopy(out)
        trial["sources"] = [_slim_dict_item(x, pref, i_spec, schema, max_str=140) for x in ordered_sources]
        if _utf8_size(trial, compact=True) < _utf8_size(out, compact=True) and is_valid(trial):
            out = trial
            compacted_fields.append("sources")
        for cap in (60, 40, 20, 10, 5, 1):
            if _utf8_size(out, compact=True) <= RESULT_TARGET_BYTES:
                break
            trial = copy.deepcopy(out)
            trial["sources"] = trial["sources"][: max(m_items, cap)]
            if _utf8_size(trial, compact=True) < _utf8_size(out, compact=True) and is_valid(trial):
                out = trial
                compacted_fields.append("sources")

    # Phase 3c: compact uncertainty lists if still over budget (never zeroing non-empty lists)
    if _utf8_size(out, compact=True) > RESULT_TARGET_BYTES and isinstance(out.get("uncertainty"), dict):
        up = obj(_resolve_safe(prop_spec("uncertainty"), schema))
        uprops = obj(up.get("properties"))
        for cap in (10, 3, 1):
            if _utf8_size(out, compact=True) <= RESULT_TARGET_BYTES:
                break
            trial = copy.deepcopy(out)
            changed = False
            for uk in ("conflicts", "advisory_issues", "blocking_issues", "boundaries"):
                cur_list = trial["uncertainty"].get(uk)
                if isinstance(cur_list, list) and cur_list:
                    um = max(_min_int_constraint(_resolve_safe(uprops.get(uk), schema) if uk in uprops else {}, "minItems"), 1)
                    nxt = cur_list[: max(um, cap)]
                    if len(nxt) < len(cur_list):
                        trial["uncertainty"][uk] = nxt
                        changed = True
            if changed and is_valid(trial):
                out = trial
                compacted_fields.append("uncertainty")

    # Phase 3d: compact answers progressively if still over budget
    if _utf8_size(out, compact=True) > RESULT_TARGET_BYTES and isinstance(out.get("answers"), list):
        ap = obj(_resolve_safe(prop_spec("answers"), schema))
        a_min = _min_int_constraint(ap, "minItems")
        a_item_spec = obj(_resolve_safe(ap.get("items"), schema)) if "items" in ap else {}
        a_props = obj(a_item_spec.get("properties"))
        s_spec = obj(_resolve_safe(a_props.get("statements"), schema)) if "statements" in a_props else {}
        s_min = _min_int_constraint(s_spec, "minItems")
        s_item_spec = obj(_resolve_safe(s_spec.get("items"), schema)) if "items" in s_spec else {}
        s_props = obj(s_item_spec.get("properties"))
        c_spec = obj(_resolve_safe(s_props.get("citations"), schema)) if "citations" in s_props else {}
        c_min = _min_int_constraint(c_spec, "minItems")
        c_item_spec = c_spec.get("items")

        for q_cap, cit_cap, text_cap in (
            (80, 3, 180),
            (40, 2, 100),
            (20, 1, 60),
            (0, 1, 40),
        ):
            if _utf8_size(out, compact=True) <= RESULT_TARGET_BYTES:
                break
            trial = copy.deepcopy(out)
            for ans in trial["answers"]:
                if not isinstance(ans, dict):
                    continue
                if q_cap <= 80 and isinstance(ans.get("question"), str):
                    ans["question"] = _truncate_str(ans["question"], text_cap)
                if isinstance(ans.get("actionable_boundary"), dict):
                    for bk, bv in list(ans["actionable_boundary"].items()):
                        if isinstance(bv, str):
                            ans["actionable_boundary"][bk] = _truncate_str(bv, text_cap)
                        elif isinstance(bv, list):
                            ans["actionable_boundary"][bk] = [_truncate_str(x, 80) if isinstance(x, str) else x for x in bv[:3]]
                stmts = arr(ans.get("statements"))
                new_stmts = []
                stmt_limit = len(stmts) if q_cap >= 40 else max(s_min, 1)
                for st in stmts[:stmt_limit]:
                    if not isinstance(st, dict):
                        new_stmts.append(st)
                        continue
                    st_copy = dict(st)
                    for tk in ("text", "version_note"):
                        if isinstance(st_copy.get(tk), str):
                            st_copy[tk] = _truncate_str(st_copy[tk], text_cap)
                    cits = arr(st_copy.get("citations"))
                    pref_c = ("doc_id", "version_id", "page", "paragraph", "anchor", "quote")
                    kept_cits = cits[: max(c_min, cit_cap)]
                    st_copy["citations"] = [
                        _slim_dict_item(ci, pref_c, c_item_spec, schema, max_str=max(24, q_cap))
                        for ci in kept_cits
                    ]
                    new_stmts.append(st_copy)
                if "statements" in ans:
                    ans["statements"] = new_stmts
            if q_cap == 0 and len(trial["answers"]) > a_min:
                while len(trial["answers"]) > a_min and _utf8_size(trial) > RESULT_TARGET_BYTES:
                    trial["answers"].pop()
            if _utf8_size(trial) < _utf8_size(out) and is_valid(trial):
                out = trial
                compacted_fields.append("answers")

    # Phase 3e: final fallback trim on any oversized remaining fields (preserve >=1 element in non-empty arrays)
    if _utf8_size(out, compact=True) > RESULT_HARD_BYTES:
        for k in sorted(out, key=lambda key: -_utf8_size(out[key], compact=True)):
            if _utf8_size(out, compact=True) <= RESULT_HARD_BYTES:
                break
            if k in ("case_id", "status"):
                continue
            ps = prop_spec(k)
            if isinstance(out[k], list) and out[k]:
                m_i = max(_min_int_constraint(ps, "minItems"), 1)
                trial = copy.deepcopy(out)
                trial[k] = trial[k][:m_i]
                if _utf8_size(trial, compact=True) < _utf8_size(out, compact=True) and is_valid(trial):
                    out = trial
                    if k in ("answers", "sources", "uncertainty"):
                        compacted_fields.append(k)
            elif isinstance(out[k], str):
                m_l = _min_int_constraint(ps, "minLength")
                trial = copy.deepcopy(out)
                trial[k] = _truncate_str(trial[k], 120, m_l)
                if _utf8_size(trial, compact=True) < _utf8_size(out, compact=True) and is_valid(trial):
                    out = trial

    use_compact = _utf8_size(out, compact=False) > RESULT_HARD_BYTES
    _annotate_change_records(
        out,
        "offloaded full result to _index/result_full.json and library index to _index/library_full.json",
        lambda cand: _utf8_size(cand, compact=use_compact) <= RESULT_HARD_BYTES and is_valid(cand),
    )
    notes.append("offloaded_result_full:_index/result_full.json")
    return out, True, unique(compacted_fields), use_compact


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
                " ".join(str(k) + "=" + cell(fmt_scalar(v))[:120] for k, v in item.items())
            )
        elif item is not None:
            snippets.append(cell(fmt_scalar(item)))
    if snippets:
        parts.append("证据 " + "；".join(snippets))
    return "- " + " · ".join(parts)


def render(inv, g, audit, body, append, unc):
    rows = [
        "# 科研知识库问答 · " + str(inv["case_id"]),
        "",
        "## 1 范围与目录",
        "已发现 " + str(len(g["documents"])) + " 项。文件指纹与权限见 library_manifest.csv。",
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
    rows += ["", "## 2 版本图谱与段落差异", "", "```mermaid", "graph LR"]
    for link in g["links"]:
        rows.append("  " + str(link["source"]) + " -->|" + str(link["kind"]) + "| " + str(link["target"]))
    for d in g["documents"]:
        rows.append(
            "  " + str(d["doc_id"]) + "[\"" + cell(Path(d["path"]).name) + " (" + str(d["version_id"]) + " / " + str(d["version_status"]) + ")\"]"
        )
    rows.append("```")
    for diff in g["version_diffs"]:
        for c in diff["changes"]:
            if c["kind"] == "unchanged":
                continue
            flags = [
                f
                for f in ("numeric_changed", "negation_changed", "threshold_changed")
                if c[f]
            ]
            rows.append(
                "- " + str(diff["lineage_id"]) + " " + str(c["kind"]) + " " + " ".join(flags) + " "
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
            if isinstance(v, list):
                rendered_v = "；".join(cell(x) for x in v) if v else "—"
            else:
                rendered_v = cell(fmt_scalar(v))
            rows.append("- " + k + " · " + rendered_v)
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
        "物化时先核对 _audit/operations.json，再对本次输出执行 --rollback --verify。",
    ]
    return compact("\n".join(rows)) + "\n"


def _brief_payload(inv, summary, audit, errors, notes):
    findings = [
        str(inv["case_id"]) + "：" + str(summary["files"]) + " 项资料，" + str(summary["citations"]) + " 条引句，"
        + str(summary["questions"]["matched"]) + "/" + str(summary["questions"]["expected"]) + " 题已核。"
    ]
    for a in audit["answers"]:
        stmt_text = "；".join(s["id"] + " " + s["text"] for s in a["statements"])
        findings.append(str(a["question_id"]) + " (" + str(a["answer_status"]) + "/" + str(a["uncertainty_level"]) + "): " + stmt_text)
    gaps = list(unique(errors))
    for a in audit["answers"]:
        missing = obj(a.get("actionable_boundary")).get("missing_or_blocked_materials")
        if isinstance(missing, list) and missing:
            gaps.append(a["question_id"] + " 缺件：" + "；".join(str(x) for x in missing))
        elif isinstance(missing, str) and missing.strip():
            gaps.append(a["question_id"] + " 缺件：" + missing.strip())
    if not gaps and notes:
        gaps.extend(unique(notes)[:2])
    return findings, unique(gaps)


def compile_candidate(w, case, body, append, overrides, output_dir=None):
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
            dict(id=a["question_id"], level=a["uncertainty_level"], details=a["actionable_boundary"])
            for a in audit["answers"]
        ],
    )
    inv_6d = copy.deepcopy(inv["inventory_6_dimensions"])
    inv_6d["version_differences"] = g["version_diffs"]
    extra = dict(
        library_manifest=g["documents"],
        inventory_6_dimensions=inv_6d,
        lineages=g["lineages"],
        version_diffs=g["version_diffs"],
        links=g["links"],
        qa_answers=audit["answers"],
        questions=inv["questions"],
        evidence=audit["citations"],
        citations=audit["citations"],
        claims=audit["claims"],
        manifest=g["documents"],
        files=g["documents"],
        documents=g["documents"],
        inventory=inv_6d,
        version_graph=g,
        conflicts=g["conflicts"],
        main_result=audit["answers"],
        result=audit["answers"],
        exceptions=errors,
    )
    base = dict(
        case_id=inv["case_id"],
        summary=summary,
        answers=audit["answers"],
        sources=audit["citations"],
        uncertainty=unc,
        change_records=[
            dict(
                action="index",
                source_sha256=inv["case_sha256"],
                notes="only local readable sources; missing access or text layers",
            )
        ],
    )
    if isinstance(schema, dict):
        variant = select_object_variant(schema, {**base, **extra})
        vprops = obj(variant.get("properties"))
        if variant.get("additionalProperties") is not False:
            for rk in arr(variant.get("required")):
                if rk in extra and rk not in base and rk not in vprops:
                    base[rk] = extra[rk]
    protected = set(base) | {
        "library_manifest",
        "inventory_6_dimensions",
        "lineages",
        "version_diffs",
        "links",
        "status",
        "blocking_issues",
        "qa_answers",
        "evidence",
        "citations",
        "claims",
    }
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
    result, offloaded, compacted_fields, compact_json = _enforce_result_budget(
        result, schema, g, inv, inv_6d, output_dir, notes
    )
    errors.extend(validate_against_contract(result, schema, notes))
    report_unc = dict(unc, advisory_issues=unique(notes), blocking_issues=unique(errors))
    report = render(inv, g, audit, body, append, report_unc)
    findings, gaps = _brief_payload(inv, summary, audit, errors, notes)
    brief = compile_final_reply_brief(
        status="partial",
        deliverables=["result.json", "qa_report.md", "evidence_citations.csv", "library_manifest.csv", "tool_trace.json"],
        findings=findings,
        warnings_or_gaps=gaps or ["待完成 consistency_auditor 终审放行。"],
        next_cmd="python3 -B \"$S/scripts/skill_runner.py\" audit --work \"$W\" --case \"$I/case.json\" --output \"$O\"",
        max_tokens=400,
        max_chars=880,
    )
    return dict(
        result=result,
        offloaded=offloaded,
        compact_json=compact_json,
        compacted_fields=compacted_fields,
        report=report,
        brief=brief,
        brief_findings=findings,
        brief_warnings=gaps,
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
    overrides = parse_json_arg(a.projection) if a.projection else {}
    case = load(a.case)
    c = compile_candidate(
        w,
        case,
        a.draft_report.read_text("utf8") if a.draft_report else "",
        a.append_missing_claims,
        obj(overrides),
        output_dir=o,
    )
    write(w / "candidate.json", c)
    down_res = downgrade(c["result"], c["blocking_issues"] + ["pending gates"], discover_output_contract(case))
    use_compact = bool(c.get("compact_json")) or _utf8_size(down_res, compact=False) > RESULT_HARD_BYTES
    write(o / "result.json", down_res, compact=use_compact)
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
    write(o / "tool_trace.json", readlines(w / "tool_trace_log.json"))
    print("pending gates", c["blocking_issues"])


if __name__ == "__main__":
    main()
