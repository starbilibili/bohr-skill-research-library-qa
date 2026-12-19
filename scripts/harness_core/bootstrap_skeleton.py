"""Bootstrap safe partial artifacts, emit pre-filled skeletons, and enforce anti-placeholder guards."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from .bounded_io import compile_final_reply_brief, now_utc_iso, write_json, write_atomic
from .common_schema import (
    DEFAULT_FALLBACK_SCHEMA,
    build_schema_placeholder,
    property_specs,
    prune_closed,
    schema_choices,
    validate_against_contract,
    with_status,
)

PLACEHOLDER_TOKEN = re.compile(r"\b(?:TODO|TBD|FIXME|PLACEHOLDER|FILL_IN|REPLACE_ME)\b", re.I)

OVERCLAIM_RX = re.compile(
    r"\b(?:proves?|proved|proven|causes?|caused|guarantees?|definitively|conclusively|establishes causal)\b"
    r"|证明因果|绝对有效|必定导致",
    re.I,
)
NEGATION_RX = re.compile(
    r"\b(?:not|no|never|cannot|can't|does not|do not|non-causal|neither|nor|without|fails to)\b"
    r"|非因果|不构成|不能证明|尚未|不保证|并非",
    re.I,
)


def _authored_strings(data: Any, skip_keys: set[str]):
    if isinstance(data, str):
        yield data
    elif isinstance(data, list):
        for item in data:
            yield from _authored_strings(item, skip_keys)
    elif isinstance(data, dict):
        for k, v in data.items():
            if k in skip_keys or k.endswith("_quote"):
                continue
            yield from _authored_strings(v, skip_keys)


def has_placeholder_guard(data: Any, skip_keys: Iterable[str] = ("quote", "raw_input", "sources", "anchor")) -> list[str]:
    """Detect banned TODO/TBD/FIXME/PLACEHOLDER markers in authored fields while allowing {{...}} tags."""
    hits: list[str] = []
    skips = set(skip_keys)
    for text in _authored_strings(data, skips):
        cleaned = re.sub(r"\{\{[^{}]*\}\}", " ", text)
        cleaned = cleaned.replace("bootstrap_placeholder_only", " ").replace(
            "bootstrap_uncomputed_fields", " "
        )
        hits.extend(m.group(0) for m in PLACEHOLDER_TOKEN.finditer(cleaned))
    return hits


def overclaim_guard(data: Any, skip_keys: Iterable[str] = ("quote", "raw_input", "sources", "anchor")) -> list[str]:
    """Detect unqualified causal or definitive overclaims in authored fields."""
    hits: list[str] = []
    skips = set(skip_keys)
    for text in _authored_strings(data, skips):
        for clause in re.split(
            r"[。；;!\n！？]|(?<!\d)(?<!\bFig)(?<!\bvs)(?<!\bal)\.(?!\d)(?=\s|$)|但|然而|不过|\b(?:but|however|yet)\b",
            text,
            flags=re.I,
        ):
            for m in OVERCLAIM_RX.finditer(clause):
                if not NEGATION_RX.search(clause[: m.end()]):
                    hits.append(m.group(0))
    return hits


def bootstrap_outputs(
    work_dir: Path,
    output_dir: Path,
    inv: dict[str, Any],
    schema: Any,
    *,
    errors: list[str] | None = None,
    current_step: str = "bootstrap",
    next_cmd: str = "",
) -> dict[str, Any]:
    """Write contract-valid partial result.json, partial_diagnostics.json, and <=400-tok brief early."""
    if (work_dir / "candidate.json").exists() and (output_dir / "result.json").exists():
        return {"bootstrapped": False, "preserved_candidate": True}

    disclosure = [
        "bootstrap_placeholder_only: uncomputed required fields are structural placeholders, not empirical results"
    ]
    uncomputed: list[str] = []
    fallback_used = False
    assets = inv.get("assets") or []
    tables = inv.get("tables") or []
    case_id = inv.get("case_id")

    try:
        result: dict[str, Any] = {
            "case_id": case_id,
            "sources": [x.get("path") or x.get("relpath") or x.get("asset_id") for x in assets],
            "uncertainty": list(errors or ["Analysis pending after bootstrap/inventory."]),
            "change_records": [f"{current_step}: initialized safe workspace"],
        }
        choices = schema_choices(schema, schema)
        target_group = choices[0] if choices else []
        for grp in choices:
            # Prefer a combinator branch compatible with partial status if present
            if any(
                (s.get("properties", {}).get("status", {}).get("const") in (None, "partial"))
                and ("partial" in (s.get("properties", {}).get("status", {}).get("enum") or ["partial"]))
                for s in grp
            ):
                target_group = grp
                break
        branch_schema = {"allOf": target_group} if len(target_group) > 1 else (target_group[0] if target_group else schema)
        for dkey in ("$defs", "definitions"):
            if isinstance(schema, dict) and dkey in schema and isinstance(branch_schema, dict):
                branch_schema = {**branch_schema, dkey: schema[dkey]}
        required: set[str] = set()
        for s in target_group:
            required.update(s.get("required") or [])

        for key in ("sources", "change_records"):
            specs = list(property_specs(branch_schema, key))
            if specs and any(validate_against_contract(result[key], sp, root_schema=schema) for sp in specs):
                alts = (
                    [[{k: x[k] for k in ("asset_id", "path", "sha256") if k in x} for x in assets]]
                    if key == "sources"
                    else [[{"step_id": current_step}]]
                )
                picked = next(
                    (c for c in alts if all(not validate_against_contract(c, sp, root_schema=schema) for sp in specs)),
                    None,
                )
                if picked is not None:
                    result[key] = picked
                else:
                    spec = {"allOf": specs} if len(specs) > 1 else specs[0]
                    result[key] = build_schema_placeholder(spec, branch_schema)
                    uncomputed.append(key)

        for key in sorted(required - set(result) - {"status"}):
            specs = list(property_specs(branch_schema, key))
            spec = {"allOf": specs} if len(specs) > 1 else (specs[0] if specs else True)
            result[key] = build_schema_placeholder(spec, branch_schema)
            uncomputed.append(key)

        if isinstance(result.get("uncertainty"), list):
            result["uncertainty"] = (
                result["uncertainty"]
                + disclosure
                + ["bootstrap_uncomputed_fields: " + (", ".join(uncomputed) or "none")]
            )

        result = prune_closed(with_status(result, schema, False), schema, schema)
        fallback_used = bool(validate_against_contract(result, schema, root_schema=schema))
    except Exception as exc:
        fallback_used = True
        disclosure.append(f"bootstrap_error: {str(exc)[:200]}")

    if fallback_used:
        fb_schema = DEFAULT_FALLBACK_SCHEMA
        result = prune_closed(
            with_status(
                {
                    "case_id": case_id,
                    "summary": {"bootstrap_placeholder_only": True},
                    "statistics": {},
                    "sources": [x.get("path") or x.get("asset_id") for x in assets],
                    "uncertainty": list(errors or ["Analysis pending"])
                    + disclosure
                    + [
                        "bootstrap_uncomputed_fields: " + (", ".join(uncomputed) or "none"),
                        "contract_unsatisfiable_at_bootstrap: result_fallback",
                    ],
                    "change_records": [f"{current_step}: fallback"],
                },
                fb_schema,
                False,
            ),
            fb_schema,
            fb_schema,
        )

    write_json(output_dir / "result.json", result)
    diag = {
        "stage": current_step,
        "case_id": case_id,
        "status": "partial",
        "tables": [t.get("table_id") for t in tables],
        "assets": [a.get("asset_id") for a in assets],
        "blocking_issues": list(errors or []),
        "uncomputed_required_fields": uncomputed,
        "bootstrap_only": True,
        "bootstrap_placeholder_only": True,
        "result_fallback": fallback_used,
        "next_cmd": next_cmd,
        "timestamp": now_utc_iso(),
    }
    write_json(work_dir / "partial_diagnostics.json", diag)

    brief_path = output_dir / "final_reply_brief.md"
    if not brief_path.exists():
        brief = compile_final_reply_brief(
            status="partial",
            deliverables=["result.json", "partial_diagnostics.json"],
            findings=[
                f"已完成 {current_step} 阶段（case_id={case_id or 'unknown'}），盘点到 {len(assets)} 个输入资产与 {len(tables)} 张结构化数据表。",
                "已写入契约合法的阶段性占位 result.json，未计算必填字段已明确披露于 uncertainty 与 partial_diagnostics.json。",
            ],
            warnings_or_gaps=(list(errors or []) + [f"未计算字段: {', '.join(uncomputed) or '待规划与执行'}"]),
            next_cmd=next_cmd,
        )
        write_atomic(brief_path, brief)
    return {"bootstrapped": True, "result_fallback": fallback_used, "uncomputed_required_fields": uncomputed}


def emit_skeletons(
    work_dir: Path,
    inv: dict[str, Any],
    schema: Any,
    *,
    plan_schema: dict[str, Any] | None = None,
    payload_schema: dict[str, Any] | None = None,
    plan_prefill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit pre-filled plan_skeleton.json, payload_skeleton.json, and skeleton_hints.json (zero TODO)."""
    tables = inv.get("tables") or []
    table_ids = [t["table_id"] for t in tables if "table_id" in t]

    if plan_prefill is not None:
        plan_skel = dict(plan_prefill)
    elif plan_schema and isinstance(plan_schema.get("properties"), dict):
        plan_skel = {}
        for prop, pspec in plan_schema["properties"].items():
            if prop in ("analysis_tables", "tables"):
                plan_skel[prop] = table_ids
            else:
                plan_skel[prop] = build_schema_placeholder(pspec, plan_schema)
        if "analysis_tables" not in plan_skel:
            plan_skel["analysis_tables"] = table_ids
    else:
        plan_skel = {
            "analysis_tables": table_ids,
            "join_specs": [],
            "column_mappings": [],
            "dedup_policy": [],
            "missing_rules": [],
            "unit_rules": [],
            "filters": [],
            "hypotheses": [],
        }

    if payload_schema and isinstance(payload_schema.get("properties"), dict):
        payload_skel = {
            prop: build_schema_placeholder(pspec, payload_schema)
            for prop, pspec in payload_schema["properties"].items()
        }
        if "uncertainty" in payload_skel and isinstance(payload_skel["uncertainty"], list):
            payload_skel["uncertainty"] = [
                "Results reflect observed sample associations under documented assumptions; not causal proof."
            ]
    else:
        payload_skel = {
            "interpretations": [],
            "join_summaries": [],
            "step_evidence": [],
            "claims": [],
            "uncertainty": [
                "Results reflect observed sample associations under documented assumptions; not causal proof."
            ],
            "contract_values": {},
        }

    required: set[str] = set()
    enum_hints: dict[str, list[Any]] = {}
    for group in schema_choices(schema, schema):
        for s in group:
            required.update(s.get("required") or [])
            for pname, pspec in (s.get("properties") or {}).items():
                if isinstance(pspec, dict) and "enum" in pspec:
                    enum_hints[pname] = pspec["enum"]

    hints = {
        "case_id": inv.get("case_id"),
        "tables": [
            {
                "table_id": t.get("table_id"),
                "path": t.get("path"),
                "n_rows": t.get("n_rows"),
                "columns": t.get("columns", []),
                "detected_faults": t.get("faults", []),
                "chemical_na_preserved": t.get("chemical_na_preserved", False),
                "duplicate_key_candidates": t.get("duplicate_key_candidates", []),
                "unit_candidates": t.get("unit_candidates", {}),
            }
            for t in tables
        ],
        "join_candidates": inv.get("schema_alignment_candidates", []),
        "required_contract_fields": sorted(required),
        "extra_required_contract_fields": sorted(
            required - {"case_id", "status", "summary", "statistics", "sources", "uncertainty", "change_records"}
        ),
        "enum_hints": enum_hints,
        "plan_item_schemas": {
            "dedup_policy_item": {"table_id": "T01", "keys": ["<key_col>"]},
            "join_specs_item": {"left_table": "T01", "right_table": "T02", "left_key": "<key>", "right_key": "<key>", "output_table": "T01_T02_joined"},
            "column_mappings_item": {"table_id": "T01", "column": "<col>", "scale": "continuous"},
            "unit_rules_item": {"table_id": "T02", "column": "<col>", "from_unit": "<unit>", "factor": 1.0},
            "hypotheses_item": {"hypothesis_id": "H01", "table_id": "<table_or_joined>", "outcome_col": "<col>", "group_col": "<col>", "method": "welch_t"},
            "preserve_chemical_na": True,
        },
    }

    assert not has_placeholder_guard(plan_skel), "plan skeleton contains banned placeholder token"
    assert not has_placeholder_guard(payload_skel), "payload skeleton contains banned placeholder token"

    write_json(work_dir / "plan_skeleton.json", plan_skel)
    write_json(work_dir / "payload_skeleton.json", payload_skel)
    write_json(work_dir / "skeleton_hints.json", hints)
    return {
        "skeleton_written": True,
        "plan_skeleton_path": "plan_skeleton.json",
        "payload_skeleton_path": "payload_skeleton.json",
        "hints_path": "skeleton_hints.json",
        "tables": table_ids,
        "extra_required_contract_fields": hints["extra_required_contract_fields"],
    }


def scaffold_draft(
    work_dir: Path,
    *,
    table_ids: list[str] | None = None,
    hypothesis_ids: list[str] | None = None,
    lock_version: str = "v1",
) -> dict[str, Any]:
    """Generate draft_scaffold.md (with {{...}} tags, zero TODO) and initialize draft.md if absent."""
    tids = table_ids or ["T01"]
    hids = hypothesis_ids or ["H01"]
    lines = [
        "# Analysis Draft Report",
        "",
        "## 1. Inventory & Data Integrity",
        *[f"- Table `{t}` kept {{{{ROW.{t}.kept}}}} rows of {{{{ROW.{t}.input_rows}}}}." for t in tids],
        "",
        "## 2. Statistical Findings",
        *[f"- Hypothesis `{h}`: method={{{{STATS.{h}.method}}}}, p={{{{STATS.{h}.p_value}}}}." for h in hids],
        "",
        "## 3. Limitations & Version",
        f"- Locked plan version: `{lock_version}`. Only association under observed assumptions is claimed.",
        "",
    ]
    draft_text = "\n".join(lines)
    assert not has_placeholder_guard(draft_text)
    write_atomic(work_dir / "draft_scaffold.md", draft_text)
    draft_path = work_dir / "draft.md"
    initialized = not draft_path.exists()
    if initialized:
        write_atomic(draft_path, draft_text)
    return {"scaffold_written": True, "draft_initialized": initialized}
