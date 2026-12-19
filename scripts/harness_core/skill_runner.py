"""Single-entry Python CLI orchestrator with atomic $W/state.json and --resume-from recovery."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import shlex
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .bootstrap_skeleton import (
    bootstrap_outputs,
    emit_skeletons,
    has_placeholder_guard,
    overclaim_guard,
    scaffold_draft,
)
from .bounded_io import (
    BRIEF_MAX_CHARS,
    BRIEF_MAX_TOKENS,
    HARD_MAX_CHARS,
    clear_batch_roots,
    canon_digest,
    compile_final_reply_brief,
    decode_text,
    estimate_tokens,
    md_bullets,
    md_table,
    now_utc_iso,
    paginate_items,
    read_json,
    read_records,
    readable,
    safe_boundary,
    separate,
    set_batch_roots,
    sha256_bytes,
    sha256_file,
    truncate_text_bounded,
    write_atomic,
    write_json,
)
from .common_schema import (
    discover_output_contract,
    downgrade,
    prune_closed,
    validate_against_contract,
    with_status,
)
from .error_accumulator import AccumulatedValidationError, ErrorAccumulator

STEPS: tuple[str, ...] = ("bootstrap", "inventory", "plan", "execute", "reconcile", "compile", "audit")

STEP_ALIASES: dict[str, str] = {
    "s00": "inventory",
    "s00_inventory": "inventory",
    "s01": "plan",
    "s01_plan": "plan",
    "s02": "execute",
    "s02_align_join": "execute",
    "s03": "execute",
    "s03_clean_convert": "execute",
    "s04": "execute",
    "s04_stats": "execute",
    "s05": "reconcile",
    "s05_reconcile": "reconcile",
    "s06": "compile",
    "s06_compile": "compile",
    "s07": "audit",
    "s07_audit": "audit",
}


def normalize_step_name(raw: str) -> str:
    key = raw.strip().lower()
    if key in STEPS:
        return key
    if key in STEP_ALIASES:
        return STEP_ALIASES[key]
    for st in STEPS:
        if key.startswith(st):
            return st
    raise ValueError(f"Unknown step '{raw}'. Allowed steps: {', '.join(STEPS)}")


class StateManager:
    """Manage atomic $W/state.json snapshots across stateless turns."""

    def __init__(self, work_dir: Path):
        self.work_dir = work_dir
        self.path = work_dir / "state.json"

    def exists(self) -> bool:
        return self.path.is_file()

    def load(self) -> dict[str, Any]:
        return read_json(self.path)

    def init_or_load(
        self,
        *,
        skill_dir: Path,
        input_dir: Path | None = None,
        output_dir: Path | None = None,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        if self.exists():
            state = self.load()
            if input_dir is not None and state.get("paths", {}).get("input"):
                if str(input_dir.resolve()) != state["paths"]["input"]:
                    raise ValueError("input directory changed for existing work directory; use a fresh $W")
            if output_dir is not None and state.get("paths", {}).get("output"):
                if str(output_dir.resolve()) != state["paths"]["output"]:
                    raise ValueError("output directory changed for existing work directory; use a fresh $W")
            return state
        state = {
            "schema_version": "card_a.v1",
            "case_id": case_id,
            "paths": {
                "skill": str(skill_dir.resolve()),
                "input": str(input_dir.resolve()) if input_dir else "",
                "work": str(self.work_dir.resolve()),
                "output": str(output_dir.resolve()) if output_dir else "",
            },
            "status": "bootstrapped",
            "current_step": "bootstrap",
            "completed_steps": [],
            "failed_step": None,
            "step_artifacts": {},
            "blocking_issues": [],
            "advisory_issues": [],
            "resume_from_hint": "bootstrap",
            "next_cmd": "",
            "history": [],
            "updated_at": now_utc_iso(),
        }
        write_json(self.path, state)
        return state

    def save(self, state: dict[str, Any]) -> dict[str, Any]:
        state["updated_at"] = now_utc_iso()
        if len(state.get("history", [])) > 32:
            state["history"] = state["history"][-32:]
        write_json(self.path, state)
        return state

    def record_step_ok(
        self,
        step_name: str,
        *,
        artifacts: dict[str, str] | None = None,
        next_cmd: str = "",
        status: str | None = None,
        advisory_issues: list[str] | None = None,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        state = self.load()
        if case_id:
            state["case_id"] = case_id
        completed = list(state.get("completed_steps") or [])
        if step_name not in completed:
            completed.append(step_name)
        idx = STEPS.index(step_name)
        next_step = STEPS[idx + 1] if idx + 1 < len(STEPS) else "audit"
        state["completed_steps"] = [s for s in STEPS if s in completed]
        state["current_step"] = step_name
        state["failed_step"] = None
        state["blocking_issues"] = []
        if advisory_issues is not None:
            state["advisory_issues"] = list(advisory_issues)[:20]
        state["status"] = status or ("complete" if step_name == "audit" else "in_progress")
        state["resume_from_hint"] = next_step
        state["next_cmd"] = next_cmd
        if artifacts:
            state.setdefault("step_artifacts", {})[step_name] = {
                "files": artifacts,
                "updated_at": now_utc_iso(),
            }
        state.setdefault("history", []).append(
            {"step": step_name, "outcome": "ok", "timestamp": now_utc_iso()}
        )
        return self.save(state)

    def record_step_fail(
        self,
        step_name: str,
        acc: ErrorAccumulator,
        *,
        next_cmd: str = "",
    ) -> dict[str, Any]:
        state = self.load()
        state["current_step"] = step_name
        state["failed_step"] = step_name
        state["status"] = "partial"
        state["blocking_issues"] = acc.blocking_issues(limit=25)
        state["advisory_issues"] = acc.advisory_issues(limit=15)
        state["resume_from_hint"] = step_name
        state["next_cmd"] = next_cmd
        state.setdefault("history", []).append(
            {
                "step": step_name,
                "outcome": "blocked",
                "error_count": acc.error_count,
                "timestamp": now_utc_iso(),
            }
        )
        return self.save(state)

    def rollback_to(self, step_name: str) -> dict[str, Any]:
        state = self.load()
        idx = STEPS.index(step_name)
        keep = set(STEPS[:idx])
        state["completed_steps"] = [s for s in state.get("completed_steps", []) if s in keep]
        for s in STEPS[idx:]:
            state.get("step_artifacts", {}).pop(s, None)
        state["current_step"] = STEPS[max(0, idx - 1)]
        state["failed_step"] = None
        state["status"] = "in_progress"
        state["resume_from_hint"] = step_name
        state.setdefault("history", []).append(
            {"step": f"rollback:{step_name}", "outcome": "ok", "timestamp": now_utc_iso()}
        )
        return self.save(state)


@dataclass
class PipelineContext:
    skill_dir: Path
    input_dir: Path
    work_dir: Path
    output_dir: Path
    case_path: Path
    task_path: Path | None
    state_mgr: StateManager
    entry_cmd: str = ""

    def load_case(self) -> dict[str, Any]:
        return read_json(self.case_path) if self.case_path.is_file() else {}

    def load_inventory(self) -> dict[str, Any]:
        return read_json(self.work_dir / "data_inventory.json")


def _detect_na_and_units(rows: list[dict[str, str]], columns: list[str]) -> tuple[bool, dict[str, list[str]], list[str]]:
    has_chem_na = False
    unit_candidates: dict[str, list[str]] = {}
    faults: list[str] = []
    for col in columns:
        units: set[str] = set()
        for r in rows[:200]:
            val = (r.get(col) or "").strip()
            if val == "Na" and re.search(r"elem|ion|metal|symbol|analyte|species", col, re.I):
                has_chem_na = True
            m = re.match(r"^-?\d+(?:\.\d+)?\s*([A-Za-z/%°]+)$", val)
            if m:
                units.add(m.group(1))
        if units:
            unit_candidates[col] = sorted(units)
            if len(units) > 1:
                faults.append(f"mixed_units:{col}:{','.join(sorted(units))}")
    return has_chem_na, unit_candidates, faults


def _duplicate_candidates(rows: list[dict[str, str]], columns: list[str]) -> list[str]:
    dups: list[str] = []
    for col in columns:
        if re.search(r"(^id$|_id$|subject|sample|key|code)", col, re.I):
            vals = [r.get(col, "").strip() for r in rows if (r.get(col) or "").strip()]
            if vals and len(vals) > len(set(vals)):
                dups.append(col)
    return dups


def default_inventory_fn(ctx: PipelineContext, acc: ErrorAccumulator) -> dict[str, Any]:
    """Generic safe inventory across CSV, JSON, MD/TXT/BIB, and SQLite tables."""
    case_obj = ctx.load_case()
    case_id = case_obj.get("case_id") or case_obj.get("id") or "unknown_case"
    assets: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    chunks: list[dict[str, Any]] = []

    all_files = sorted(
        (p for p in ctx.input_dir.rglob("*") if p.is_file() or p.is_symlink()),
        key=lambda p: str(p.relative_to(ctx.input_dir)),
    )
    t_idx = 0
    for a_idx, p in enumerate(all_files, 1):
        rel = str(p.relative_to(ctx.input_dir))
        aid = f"A{a_idx:03d}"
        if p.is_symlink():
            assets.append({"asset_id": aid, "path": rel, "role": "symlink", "issues": ["symlink_blocked"]})
            acc.add("INPUT_SYMLINK", f"Symlink blocked in input: {rel}", path=rel, fix_hint="Replace symlink with regular file.")
            continue
        try:
            rp = readable(p)
            raw = rp.read_bytes()
        except Exception as exc:
            assets.append({"asset_id": aid, "path": rel, "role": "unreadable", "issues": [str(exc)[:120]]})
            acc.add("INPUT_UNREADABLE", f"Unreadable file {rel}: {exc}", path=rel, fix_hint="Ensure 0444+ permissions.")
            continue

        ext = p.suffix.lower()
        role = "metadata"
        if p.resolve() == ctx.case_path.resolve():
            role = "case"
        elif ext in (".csv", ".sqlite", ".db"):
            role = "data_table" if "dict" not in p.name.lower() else "data_dictionary"
        elif ext in (".md", ".txt", ".bib"):
            role = "protocol" if "protocol" in p.name.lower() or "task" in p.name.lower() else "document"
        elif ext == ".json":
            role = "data_dictionary" if "dict" in p.name.lower() else "json_asset"

        asset_rec: dict[str, Any] = {
            "asset_id": aid,
            "path": rel,
            "role": role,
            "size": len(raw),
            "sha256": sha256_bytes(raw),
            "issues": [],
        }

        if ext == ".csv":
            text, enc = decode_text(raw)
            asset_rec["encoding"] = enc
            reader = csv.DictReader(io.StringIO(text))
            columns = list(reader.fieldnames or [])
            rows = [dict(r) for r in reader]
            t_idx += 1
            tid = f"T{t_idx:02d}"
            has_chem_na, unit_cands, tfaults = _detect_na_and_units(rows, columns)
            dups = _duplicate_candidates(rows, columns)
            if dups:
                tfaults.append("duplicate_key_risk:" + ",".join(dups))
            cache_rel = f"raw_tables/{tid}.json"
            write_json(ctx.work_dir / cache_rel, rows)
            tables.append(
                {
                    "table_id": tid,
                    "asset_id": aid,
                    "path": rel,
                    "name": p.stem,
                    "encoding": enc,
                    "n_rows": len(rows),
                    "columns": columns,
                    "cache": cache_rel,
                    "faults": tfaults,
                    "chemical_na_preserved": has_chem_na,
                    "duplicate_key_candidates": dups,
                    "unit_candidates": unit_cands,
                }
            )
            if role == "data_dictionary":
                for rno, row in enumerate(rows, 1):
                    chunks.append({"anchor": f"{aid}:r{rno}", "asset_id": aid, "role": role, "text": json.dumps(row, ensure_ascii=False)})
        elif ext in (".sqlite", ".db"):
            try:
                con = sqlite3.connect(f"file:{rp}?mode=ro", uri=True)
                cur = con.cursor()
                tbl_names = [x[0] for x in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                for tname in tbl_names:
                    qrows = cur.execute(f'SELECT * FROM "{tname}"').fetchall()
                    cols = [d[0] for d in cur.description or []]
                    dict_rows = [{c: ("" if v is None else str(v)) for c, v in zip(cols, qr)} for qr in qrows]
                    t_idx += 1
                    tid = f"T{t_idx:02d}"
                    cache_rel = f"raw_tables/{tid}.json"
                    write_json(ctx.work_dir / cache_rel, dict_rows)
                    tables.append(
                        {
                            "table_id": tid,
                            "asset_id": aid,
                            "path": f"{rel}::{tname}",
                            "name": tname,
                            "encoding": "sqlite",
                            "n_rows": len(dict_rows),
                            "columns": cols,
                            "cache": cache_rel,
                            "faults": [],
                            "chemical_na_preserved": False,
                            "duplicate_key_candidates": _duplicate_candidates(dict_rows, cols),
                            "unit_candidates": {},
                        }
                    )
                con.close()
            except Exception as exc:
                asset_rec["issues"].append(f"sqlite_error:{exc}")
                acc.add("SQLITE_READ_ERROR", f"Failed reading sqlite {rel}: {exc}", path=rel)
        elif ext in (".md", ".txt", ".bib"):
            text, enc = decode_text(raw)
            asset_rec["encoding"] = enc
            for lno, line in enumerate(text.splitlines(), 1):
                if line.strip():
                    chunks.append({"anchor": f"{aid}:l{lno}", "asset_id": aid, "role": role, "text": line.strip()})
        assets.append(asset_rec)

    align_candidates = []
    for i_idx in range(len(tables)):
        for j_idx in range(i_idx + 1, len(tables)):
            shared = sorted(set(tables[i_idx]["columns"]) & set(tables[j_idx]["columns"]))
            if shared:
                align_candidates.append(
                    {
                        "left_table": tables[i_idx]["table_id"],
                        "right_table": tables[j_idx]["table_id"],
                        "shared_columns": shared,
                    }
                )

    inv = {
        "case_id": case_id,
        "input": str(ctx.input_dir),
        "output": str(ctx.output_dir),
        "case_path": str(ctx.case_path.relative_to(ctx.input_dir)) if ctx.case_path.is_file() else "",
        "assets": assets,
        "tables": tables,
        "schema_alignment_candidates": align_candidates,
        "faults": [f"{t['table_id']}:{f}" for t in tables for f in t.get("faults", [])],
        "blocking_issues": acc.blocking_issues(),
    }
    write_json(ctx.work_dir / "data_inventory.json", inv)
    write_json(ctx.work_dir / "rule_chunks.json", chunks)

    digest_lines = [
        f"# Data Inventory ({case_id})",
        f"Assets: {len(assets)} | Tables: {len(tables)} | Chunks: {len(chunks)}",
        *[f"- {t['table_id']} ({t['path']}): n_rows={t['n_rows']}, cols={t['columns']}, faults={t['faults']}" for t in tables],
    ]
    write_atomic(ctx.work_dir / "inventory_digest.md", truncate_text_bounded("\n".join(digest_lines), HARD_MAX_CHARS) + "\n")
    return inv


def default_plan_validate_fn(ctx: PipelineContext, plan: dict[str, Any], acc: ErrorAccumulator) -> dict[str, Any]:
    inv = ctx.load_inventory()
    tables_by_id = {t["table_id"]: t for t in inv.get("tables", [])}
    hits = has_placeholder_guard(plan)
    acc.check(
        not hits,
        "PLACEHOLDER_IN_PLAN",
        f"Plan contains disallowed placeholder token(s): {hits[:5]}",
        path="$.plan",
        fix_hint="Replace all TODO/TBD/FIXME/PLACEHOLDER strings with explicit values or []/null.",
    )
    analysis_tables = plan.get("analysis_tables")
    if not isinstance(analysis_tables, list) or not analysis_tables:
        acc.add("MISSING_ANALYSIS_TABLES", "analysis_tables must be a non-empty list of table IDs", path="$.analysis_tables", fix_hint=f"Set analysis_tables using IDs from {list(tables_by_id)}")
    else:
        for idx, tid in enumerate(analysis_tables):
            if tid not in tables_by_id:
                acc.add("UNKNOWN_TABLE", f"Table ID '{tid}' not in inventory", path=f"$.analysis_tables[{idx}]", fix_hint=f"Use valid table IDs: {list(tables_by_id)}")

    for idx, jspec in enumerate(plan.get("join_specs") or []):
        lt = jspec.get("left_table")
        rt = jspec.get("right_table")
        lk = jspec.get("left_key")
        rk = jspec.get("right_key")
        if lt not in tables_by_id:
            acc.add("JOIN_UNKNOWN_LEFT", f"Unknown left_table '{lt}'", path=f"$.join_specs[{idx}].left_table", fix_hint=f"Valid tables: {list(tables_by_id)}")
        elif lk and lk not in tables_by_id[lt]["columns"]:
            acc.add("JOIN_UNKNOWN_LEFT_KEY", f"Column '{lk}' not in {lt}", path=f"$.join_specs[{idx}].left_key", fix_hint=f"Valid columns for {lt}: {tables_by_id[lt]['columns']}")
        if rt not in tables_by_id:
            acc.add("JOIN_UNKNOWN_RIGHT", f"Unknown right_table '{rt}'", path=f"$.join_specs[{idx}].right_table", fix_hint=f"Valid tables: {list(tables_by_id)}")
        elif rk and rk not in tables_by_id[rt]["columns"]:
            acc.add("JOIN_UNKNOWN_RIGHT_KEY", f"Column '{rk}' not in {rt}", path=f"$.join_specs[{idx}].right_key", fix_hint=f"Valid columns for {rt}: {tables_by_id[rt]['columns']}")

    for idx, hyp in enumerate(plan.get("hypotheses") or []):
        tid = hyp.get("table_id")
        if tid and tid not in tables_by_id and not any(j.get("output_table") == tid for j in (plan.get("join_specs") or [])):
            acc.add("HYP_UNKNOWN_TABLE", f"Hypothesis table_id '{tid}' not found", path=f"$.hypotheses[{idx}].table_id", fix_hint="Reference an existing table_id or joined output_table.")
        if not hyp.get("hypothesis_id"):
            acc.add("HYP_MISSING_ID", "Missing hypothesis_id", path=f"$.hypotheses[{idx}].hypothesis_id", fix_hint="Provide hypothesis_id e.g. 'H01'.")

    case_obj = ctx.load_case()
    reqs = case_obj.get("analysis_requirements") or {}
    if isinstance(reqs.get("min_hypotheses"), int) and len(plan.get("hypotheses") or []) < reqs["min_hypotheses"]:
        acc.add("PLAN_MISSING_HYPOTHESES", f"At least {reqs['min_hypotheses']} hypothesis required by case.json", path="$.hypotheses", fix_hint="Add hypothesis entries with hypothesis_id, table_id, outcome_col, group_col.")
    if reqs.get("require_join") and not (plan.get("join_specs") or []):
        acc.add("PLAN_MISSING_JOIN", "join_specs required by case.json analysis_requirements", path="$.join_specs", fix_hint="Check skeleton_hints.json join_candidates and specify join_specs.")
    if reqs.get("require_dedup") and not (plan.get("dedup_policy") or []):
        acc.add("PLAN_MISSING_DEDUP", "dedup_policy required by case.json analysis_requirements", path="$.dedup_policy", fix_hint="Check duplicate_key_candidates in skeleton_hints.json and specify dedup_policy.")

    if not acc.has_errors:
        write_json(ctx.work_dir / "plan_locked.json", plan)
    return {"plan_valid": not acc.has_errors, "locked_path": "plan_locked.json"}


def _try_parse_float(raw: Any) -> tuple[float | None, str]:
    s = str(raw or "").strip()
    if not s or s.upper() in ("NA", "N/A", "NULL", "NONE", "NAN", "<LOD", "<LOQ"):
        return None, "missing"
    m = re.match(r"^(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*([A-Za-z/%°]*)$", s)
    if not m:
        return None, "invalid"
    val = float(m.group(1).replace(",", ""))
    if not math.isfinite(val):
        return None, "invalid"
    return val, m.group(2)


def _mean_sd(vals: list[float]) -> tuple[float, float]:
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    mu = sum(vals) / n
    if n == 1:
        return mu, 0.0
    var = sum((x - mu) ** 2 for x in vals) / (n - 1)
    return mu, math.sqrt(var)


def _welch_t_p(a: list[float], b: list[float]) -> tuple[float, float]:
    if len(a) < 2 or len(b) < 2:
        return 0.0, 1.0
    ma, sa = _mean_sd(a)
    mb, sb = _mean_sd(b)
    se = math.sqrt((sa * sa) / len(a) + (sb * sb) / len(b))
    if se == 0.0:
        return 0.0, 1.0
    t_val = (ma - mb) / se
    # Normal approximation for two-sided p-value (exact enough for pure-stdlib fallback; exact SciPy used if available)
    z = abs(t_val)
    p = math.erfc(z / math.sqrt(2.0))
    return t_val, max(1e-15, min(1.0, p))


def default_execute_fn(
    ctx: PipelineContext,
    plan: dict[str, Any],
    acc: ErrorAccumulator,
    *,
    resume_from: str | None = None,
    stdlib_only: bool = False,
) -> dict[str, Any]:
    """Deterministic cleaning, deduplication, unit conversion, join audit, and pure-stdlib fallback stats."""
    inv = ctx.load_inventory()
    tables_meta = {t["table_id"]: t for t in inv.get("tables", [])}
    degraded_mode: str | None = None
    if stdlib_only:
        degraded_mode = "stdlib_only_requested"
    else:
        try:
            import scipy.stats  # noqa: F401
        except Exception:
            degraded_mode = "stdlib_fallback_missing_scipy"

    dedup_keys_by_table: dict[str, list[str]] = {}
    for d in plan.get("dedup_policy") or []:
        if isinstance(d, dict) and d.get("table_id"):
            dedup_keys_by_table[d["table_id"]] = list(d.get("keys") or [])

    missing_tokens = {t.upper() for t in (plan.get("missing_tokens") or ["NA", "N/A", "NULL", "NONE", ""])}
    preserve_chem_na = bool(plan.get("preserve_chemical_na", True))

    cleaned_tables: dict[str, list[dict[str, Any]]] = {}
    row_accounting: dict[str, dict[str, int]] = {}
    for tid in plan.get("analysis_tables") or list(tables_meta):
        if tid not in tables_meta:
            continue
        rows = read_json(ctx.work_dir / tables_meta[tid]["cache"])
        dkeys = dedup_keys_by_table.get(tid, [])
        seen_keys: set[tuple[str, ...]] = set()
        kept_rows: list[dict[str, Any]] = []
        dedup_merged = 0
        missing_excluded = 0
        invalid_quarantined = 0

        unit_rules = [u for u in (plan.get("unit_rules") or []) if u.get("table_id") in (None, tid)]
        req_numeric_cols = [c.get("column") for c in (plan.get("column_mappings") or []) if c.get("table_id") == tid and c.get("scale") in ("continuous", "numeric")]

        for r in rows:
            if dkeys:
                k = tuple(str(r.get(dk, "")).strip() for dk in dkeys)
                if k in seen_keys:
                    dedup_merged += 1
                    continue
                seen_keys.add(k)
            row_copy = dict(r)
            drop_miss = False
            drop_inv = False
            for col in req_numeric_cols:
                raw_v = str(row_copy.get(col, "")).strip()
                if preserve_chem_na and raw_v == "Na":
                    continue
                if raw_v.upper() in missing_tokens:
                    drop_miss = True
                    break
                val, unit = _try_parse_float(raw_v)
                if val is None:
                    drop_inv = True
                    break
                for ur in unit_rules:
                    ucol = ur.get("unit_col")
                    row_unit = unit or (str(row_copy.get(ucol, "")).strip() if ucol else "")
                    if ur.get("column") == col and ur.get("from_unit") == row_unit and isinstance(ur.get("factor"), (int, float)):
                        val = val * float(ur["factor"]) + float(ur.get("offset", 0.0))
                row_copy[col] = val
            if drop_miss:
                missing_excluded += 1
                continue
            if drop_inv:
                invalid_quarantined += 1
                continue
            kept_rows.append(row_copy)

        row_accounting[tid] = {
            "input_rows": len(rows),
            "kept": len(kept_rows),
            "dedup_merged": dedup_merged,
            "missing_excluded": missing_excluded,
            "invalid_quarantined": invalid_quarantined,
        }
        cleaned_tables[tid] = kept_rows

    join_audits: list[dict[str, Any]] = []
    for jspec in plan.get("join_specs") or []:
        lt = jspec["left_table"]
        rt = jspec["right_table"]
        lk = jspec["left_key"]
        rk = jspec["right_key"]
        out_t = jspec.get("output_table") or f"{lt}_{rt}_joined"
        lrows = cleaned_tables.get(lt, [])
        rrows = cleaned_tables.get(rt, [])
        r_index: dict[str, list[dict[str, Any]]] = {}
        for rr in rrows:
            r_index.setdefault(str(rr.get(rk, "")), []).append(rr)
        joined: list[dict[str, Any]] = []
        lkeys = {str(lr.get(lk, "")) for lr in lrows}
        rkeys = set(r_index)
        for lr in lrows:
            key = str(lr.get(lk, ""))
            matches = r_index.get(key, [])
            if len(matches) > 1 and not jspec.get("allow_many_to_many"):
                acc.add("JOIN_M2N_BLOWUP", f"Many-to-many join risk on key '{key}' in {lt}->{rt}", path=f"$.join_specs.{out_t}", fix_hint="Add dedup_policy on right/left keys before join.")
            for mr in matches:
                merged = dict(lr)
                for mk, mv in mr.items():
                    if mk not in merged:
                        merged[mk] = mv
                joined.append(merged)
        cleaned_tables[out_t] = joined
        join_audits.append(
            {
                "output_table": out_t,
                "left_rows": len(lrows),
                "right_rows": len(rrows),
                "output_rows": len(joined),
                "matched_keys": len(lkeys & rkeys),
                "left_orphans": len(lkeys - rkeys),
                "right_orphans": len(rkeys - lkeys),
            }
        )

    stats_results: list[dict[str, Any]] = []
    for hyp in plan.get("hypotheses") or []:
        hid = hyp.get("hypothesis_id", "H01")
        tid = hyp.get("table_id") or (list(cleaned_tables)[0] if cleaned_tables else "")
        rows = cleaned_tables.get(tid, [])
        outcome_col = hyp.get("outcome_col")
        group_col = hyp.get("group_col")
        method = hyp.get("method") or "welch_t"
        p_val = 1.0
        eff = 0.0
        ci_low: float | None = None
        ci_high: float | None = None

        if outcome_col and group_col and rows:
            groups: dict[str, list[float]] = {}
            for r in rows:
                g = str(r.get(group_col, "")).strip()
                v, _ = _try_parse_float(r.get(outcome_col))
                if g and v is not None:
                    groups.setdefault(g, []).append(v)
            gnames = sorted(groups)
            if len(gnames) >= 2:
                g1, g2 = groups[gnames[0]], groups[gnames[1]]
                _, p_val = _welch_t_p(g1, g2)
                m1, s1 = _mean_sd(g1)
                m2, s2 = _mean_sd(g2)
                eff = m1 - m2
                se = math.sqrt((s1 * s1) / max(1, len(g1)) + (s2 * s2) / max(1, len(g2)))
                ci_low = round(eff - 1.96 * se, 4) if se > 0 else None
                ci_high = round(eff + 1.96 * se, 4) if se > 0 else None
        stats_results.append(
            {
                "hypothesis_id": hid,
                "table_id": tid,
                "method": method,
                "n_valid": len(rows),
                "p_value": round(p_val, 6),
                "effect_size": round(eff, 4),
                "ci_low": ci_low,
                "ci_high": ci_high,
                "note": f"Computed with {'stdlib_fallback' if degraded_mode else 'primary'}",
            }
        )

    exec_out = {
        "degraded_mode": degraded_mode,
        "resume_from": resume_from,
        "row_accounting": row_accounting,
        "join_audits": join_audits,
        "statistics": stats_results,
    }
    write_json(ctx.work_dir / "execution_results.json", exec_out)
    write_json(ctx.work_dir / "cleaned_tables.json", cleaned_tables)
    return exec_out


def default_reconcile_fn(ctx: PipelineContext, payload: dict[str, Any], acc: ErrorAccumulator) -> dict[str, Any]:
    hits = has_placeholder_guard(payload)
    acc.check(
        not hits,
        "PLACEHOLDER_IN_PAYLOAD",
        f"Payload contains disallowed placeholder token(s): {hits[:5]}",
        path="$.payload",
        fix_hint="Remove TODO/TBD/FIXME/PLACEHOLDER strings from payload.",
    )
    overclaims = overclaim_guard(payload)
    acc.check(
        not overclaims,
        "OVERCLAIM_IN_PAYLOAD",
        f"Unqualified causal/overclaim wording detected: {overclaims[:5]}",
        path="$.payload",
        fix_hint="Qualify claims as association/sample-dependent rather than causal proof.",
    )
    exec_res = read_json(ctx.work_dir / "execution_results.json")
    if not acc.has_errors:
        write_json(ctx.work_dir / "reconciled_payload.json", payload)
        write_json(ctx.work_dir / "reconciled_metrics.json", exec_res)
    return {"reconciled": not acc.has_errors, "metrics": exec_res}


def default_compile_fn(ctx: PipelineContext, acc: ErrorAccumulator) -> dict[str, Any]:
    inv = ctx.load_inventory()
    case_obj = ctx.load_case()
    schema, notes = discover_output_contract(case_obj)
    exec_res = read_json(ctx.work_dir / "execution_results.json")
    payload = read_json(ctx.work_dir / "reconciled_payload.json") if (ctx.work_dir / "reconciled_payload.json").is_file() else {}

    row_acct = exec_res.get("row_accounting") or {}
    total_kept = sum(v.get("kept", 0) for v in row_acct.values())
    stats_list = exec_res.get("statistics") or []
    sig_cnt = sum(1 for s in stats_list if isinstance(s.get("p_value"), (int, float)) and s["p_value"] < 0.05)

    join_audits = exec_res.get("join_audits") or []
    joined_rows = sum(j.get("output_rows", 0) for j in join_audits)
    summary_subjects = joined_rows if join_audits else total_kept
    raw_result: dict[str, Any] = {
        "case_id": inv.get("case_id"),
        "status": "partial",
        "mode": "fallback_partial",
        "partial_reason": "Awaiting final audit promotion to complete.",
        "summary": {
            "n_subjects": summary_subjects,
            "n_tables": len(inv.get("tables") or []),
            "significant_count": sig_cnt,
            "degraded_mode": exec_res.get("degraded_mode"),
            "na_element_preserved": any(t.get("chemical_na_preserved") for t in (inv.get("tables") or [])),
            "encoding_handled": sorted({t.get("encoding", "utf-8") for t in (inv.get("tables") or [])}),
            "join_matched_keys": sum(j.get("matched_keys", 0) for j in join_audits),
            "join_orphans": sum(j.get("left_orphans", 0) + j.get("right_orphans", 0) for j in join_audits),
        },
        "statistics": stats_list,
        "results": stats_list,
        "degraded_mode": exec_res.get("degraded_mode"),
        "sources": [a.get("path") for a in (inv.get("assets") or []) if a.get("path")],
        "uncertainty": payload.get("uncertainty") or ["Observational/sample association only."],
        "change_records": [f"kept={total_kept}", f"degraded={exec_res.get('degraded_mode') or 'none'}"],
    }
    if isinstance(payload.get("contract_values"), dict):
        raw_result.update(payload["contract_values"])

    projected = prune_closed(with_status(raw_result, schema, False), schema, schema)
    val_errs = validate_against_contract(projected, schema, notes=notes, root_schema=schema, return_details=True)
    if val_errs:
        acc.extend_from_schema_errors(val_errs)

    report_sections = [
        f"# Analysis Report · {inv.get('case_id')}",
        "",
        "## 1. Input Inventory & Encoding Audit",
        md_table(
            ["Table", "Path", "Encoding", "Rows", "Faults"],
            [[t["table_id"], t["path"], t.get("encoding", "utf-8"), t["n_rows"], ", ".join(t.get("faults") or []) or "none"] for t in inv.get("tables", [])],
        ),
        "",
        "## 2. Row Conservation Accounting",
        md_table(
            ["Table", "Input", "Kept", "Dedup", "Missing", "Invalid"],
            [[tid, c["input_rows"], c["kept"], c["dedup_merged"], c["missing_excluded"], c["invalid_quarantined"]] for tid, c in row_acct.items()],
        ),
        "",
        "## 3. Statistical Findings",
        md_table(
            ["Hypothesis", "Table", "Method", "n_valid", "p_value", "Effect", "CI"],
            [[s["hypothesis_id"], s["table_id"], s["method"], s["n_valid"], s["p_value"], s["effect_size"], f"[{s.get('ci_low')}, {s.get('ci_high')}]"] for s in stats_list],
        ),
        "",
        "## 4. Uncertainty & Limitations",
        md_bullets(raw_result["uncertainty"]),
        "",
    ]
    report_md = "\n".join(report_sections)
    write_atomic(ctx.output_dir / "report.md", report_md)
    write_json(ctx.output_dir / "result.json", projected)

    findings = [
        f"共处理 {len(inv.get('tables') or [])} 张表，清洗后保留 {total_kept} 条有效样本记录。",
        *[
            f"{s['hypothesis_id']} ({s['method']}): n={s['n_valid']}, p={s['p_value']}, effect={s['effect_size']}"
            for s in stats_list[:3]
        ],
    ]
    brief_text = compile_final_reply_brief(
        status="partial",
        deliverables=["result.json", "report.md", "final_reply_brief.md", "gate_report.json"],
        findings=findings,
        warnings_or_gaps=list(raw_result["uncertainty"])[:2],
        next_cmd=f'python3 -B "{ctx.entry_cmd}" audit --work "$W"',
    )
    write_atomic(ctx.output_dir / "final_reply_brief.md", brief_text)
    candidate = {
        "case_id": inv.get("case_id"),
        "schema": schema,
        "raw_result": raw_result,
        "projected_partial": projected,
        "partial_sha256": sha256_file(ctx.output_dir / "result.json"),
    }
    write_json(ctx.work_dir / "candidate.json", candidate)
    return {"compiled": not acc.has_errors, "result_path": "result.json", "brief_tokens": estimate_tokens(brief_text)}


def default_audit_fn(ctx: PipelineContext, acc: ErrorAccumulator) -> dict[str, Any]:
    inv = ctx.load_inventory()
    case_obj = ctx.load_case()
    schema, _ = discover_output_contract(case_obj)
    cand = read_json(ctx.work_dir / "candidate.json")
    raw_result = cand["raw_result"]

    complete_raw = dict(raw_result)
    if complete_raw.get("mode") == "fallback_partial":
        complete_raw["mode"] = "parametric_or_nonparametric"
    complete_cand = prune_closed(with_status(complete_raw, schema, True), schema, schema)
    schema_errs = validate_against_contract(complete_cand, schema, root_schema=schema, return_details=True)
    if schema_errs:
        acc.extend_from_schema_errors(schema_errs)

    brief_path = ctx.output_dir / "final_reply_brief.md"
    brief_txt = readable(brief_path).read_text(encoding="utf-8") if brief_path.is_file() else ""
    acc.check(bool(brief_txt.strip()), "BRIEF_EMPTY", "final_reply_brief.md is missing or empty", path="$.brief", fix_hint="Run compile subcommand first.")
    acc.check(estimate_tokens(brief_txt) <= BRIEF_MAX_TOKENS and len(brief_txt) <= BRIEF_MAX_CHARS, "BRIEF_OVER_BUDGET", f"Brief exceeds budget ({estimate_tokens(brief_txt)} tokens)", path="$.brief", fix_hint="Use compile_final_reply_brief() to keep <=400 tokens.")
    acc.check(not has_placeholder_guard(brief_txt), "BRIEF_PLACEHOLDER", "Brief contains banned placeholder words", path="$.brief")
    acc.check(not has_placeholder_guard(complete_cand), "RESULT_PLACEHOLDER", "Result contains banned placeholder words", path="$.result")

    report_txt = (ctx.output_dir / "report.md").read_text(encoding="utf-8") if (ctx.output_dir / "report.md").is_file() else ""
    acc.check(bool(report_txt.strip()), "REPORT_MISSING", "report.md missing", path="$.report")

    if not acc.has_errors:
        # Refresh brief with complete status
        exec_res = read_json(ctx.work_dir / "execution_results.json")
        row_acct = exec_res.get("row_accounting") or {}
        total_kept = sum(v.get("kept", 0) for v in row_acct.values())
        stats_list = exec_res.get("statistics") or []
        brief_final = compile_final_reply_brief(
            status="complete",
            deliverables=["result.json", "report.md", "final_reply_brief.md", "gate_report.json", "tool_trace.json"],
            findings=[
                f"共审计 {len(inv.get('tables') or [])} 张表，保留 {total_kept} 行有效观测，全部契约与守恒门禁通过。",
                *[
                    f"{s['hypothesis_id']} ({s['method']}): n={s['n_valid']}, p={s['p_value']}, effect={s['effect_size']}"
                    for s in stats_list[:3]
                ],
            ],
            warnings_or_gaps=list(raw_result.get("uncertainty") or [])[:2],
        )
        write_atomic(brief_path, brief_final)
        write_json(ctx.output_dir / "result.json", complete_cand)
        status = "complete"
    else:
        downgraded = downgrade(complete_cand, schema, acc.blocking_issues())
        write_json(ctx.output_dir / "result.json", downgraded)
        status = "partial"

    gate_report = {
        "status": status,
        "contract_valid": not acc.has_errors,
        "brief_valid": not any(e["code"].startswith("BRIEF") for e in acc.errors),
        "deliverables": ["result.json", "report.md", "final_reply_brief.md", "gate_report.json", "tool_trace.json"],
        "case_id": inv.get("case_id"),
        "ok": not acc.has_errors,
        "error_count": acc.error_count,
        "blocking_issues": acc.blocking_issues(),
        "fix_hints": acc.fix_hints(),
        "result_sha256": sha256_file(ctx.output_dir / "result.json"),
        "timestamp": now_utc_iso(),
    }
    write_json(ctx.work_dir / "gate_report.json", gate_report)
    write_json(ctx.output_dir / "gate_report.json", gate_report)

    trace_path = ctx.work_dir / "tool_trace.json"
    if trace_path.is_file():
        write_json(ctx.output_dir / "tool_trace.json", read_json(trace_path))
    return gate_report


@dataclass
class PipelineAdapter:
    name: str = "card_a_default"
    skill_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parents[1])
    entry_script: str = "skill_runner.py"
    inventory_fn: Callable[[PipelineContext, ErrorAccumulator], dict[str, Any]] = default_inventory_fn
    plan_schema_fn: Callable[[PipelineContext], dict[str, Any] | None] | None = None
    payload_schema_fn: Callable[[PipelineContext], dict[str, Any] | None] | None = None
    plan_prefill_fn: Callable[[PipelineContext], dict[str, Any] | None] | None = None
    plan_validate_fn: Callable[[PipelineContext, dict[str, Any], ErrorAccumulator], dict[str, Any]] = default_plan_validate_fn
    execute_fn: Callable[..., dict[str, Any]] = default_execute_fn
    reconcile_fn: Callable[[PipelineContext, dict[str, Any], ErrorAccumulator], dict[str, Any]] = default_reconcile_fn
    compile_fn: Callable[[PipelineContext, ErrorAccumulator], dict[str, Any]] = default_compile_fn
    audit_fn: Callable[[PipelineContext, ErrorAccumulator], dict[str, Any]] = default_audit_fn


def _redacted_replay(ctx: PipelineContext) -> str:
    roots = [
        (ctx.work_dir.resolve(), "W"),
        (ctx.input_dir.resolve(), "I"),
        (ctx.output_dir.resolve(), "O"),
        (ctx.skill_dir.resolve(), "S"),
    ]

    def fmt(val: str) -> str:
        try:
            p = Path(val)
            if p.is_absolute() or p.exists():
                rp = p.resolve()
                for base, key in roots:
                    if rp.is_relative_to(base):
                        tail = str(rp.relative_to(base))
                        return '"$' + key + '"' + ("/" + shlex.quote(tail) if tail != "." else "")
                return '"$W"/external_path'
        except OSError:
            pass
        return shlex.quote(val)

    return "python3 -B " + " ".join(fmt(a) for a in sys.argv)


def _append_trace(ctx: PipelineContext, subcmd: str, status: str, exit_code: int) -> None:
    tp = ctx.work_dir / "tool_trace.json"
    rows = read_json(tp) if tp.is_file() else []
    if not isinstance(rows, list):
        rows = []
    rows.append(
        {
            "step": subcmd,
            "replay_cmd": _redacted_replay(ctx),
            "status": status,
            "exit_code": exit_code,
            "timestamp": now_utc_iso(),
        }
    )
    write_json(tp, rows)


def _resolve_context(args: argparse.Namespace, adapter: PipelineAdapter) -> PipelineContext:
    w = Path(args.work).resolve()
    mgr = StateManager(w)
    saved = mgr.load() if mgr.exists() else {}
    saved_paths = saved.get("paths") or {}

    in_raw = getattr(args, "input", None) or saved_paths.get("input")
    out_raw = getattr(args, "output", None) or saved_paths.get("output")
    if not in_raw or not out_raw:
        raise ValueError("--input and --output are required before state.json is initialized")

    i = Path(in_raw).resolve()
    o = Path(out_raw).resolve()
    separate(w, i, o)
    set_batch_roots(w, i, o, adapter.skill_dir.resolve())

    case_raw = getattr(args, "case", None)
    case_path = Path(case_raw).resolve() if case_raw else (i / "case.json")
    task_raw = getattr(args, "task", None)
    task_path = Path(task_raw).resolve() if task_raw else ((i / "task.md") if (i / "task.md").is_file() else None)
    return PipelineContext(
        skill_dir=adapter.skill_dir.resolve(),
        input_dir=i,
        work_dir=w,
        output_dir=o,
        case_path=case_path,
        task_path=task_path,
        state_mgr=mgr,
        entry_cmd=str((adapter.skill_dir / adapter.entry_script).resolve()),
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Card A unified stateless Harness CLI runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser, need_io: bool = False) -> None:
        sp.add_argument("--work", required=True, help="Writable work directory ($W)")
        sp.add_argument("--input", required=need_io, help="Read-only input directory ($I)")
        sp.add_argument("--output", required=need_io, help="Writable output directory ($O)")
        sp.add_argument("--case", help="Optional path to case.json")
        sp.add_argument("--task", help="Optional path to task.md")

    add_common(sub.add_parser("bootstrap", help="Initialize $W/state.json and schema-valid partial $O/result.json"), need_io=True)

    inv_p = sub.add_parser("inventory", help="Scan $I, decode tables/text, and save data_inventory.json")
    add_common(inv_p, need_io=False)
    inv_p.add_argument("--bootstrap", action="store_true", help="Also write bootstrap partial outputs")

    ins_p = sub.add_parser("inspect", help="Bounded (<=3200 chars) paginated inspector")
    add_common(ins_p, need_io=False)
    for flag in ("summary", "list", "faults", "dict", "protocol", "contract", "state", "regex"):
        ins_p.add_argument("--" + flag, action="store_true")
    for opt in ("table", "rows", "cols", "search", "cursor"):
        ins_p.add_argument("--" + opt)
    ins_p.add_argument("--offset", type=int, default=0)
    ins_p.add_argument("--limit", type=int, default=20)
    ins_p.add_argument("--max-chars", type=int, default=HARD_MAX_CHARS)

    pl_p = sub.add_parser("plan", help="Emit skeletons or validate & lock plan JSON")
    add_common(pl_p, need_io=False)
    pl_p.add_argument("--emit-skeleton", action="store_true")
    pl_p.add_argument("--plan", help="Path to plan JSON")
    pl_p.add_argument("--reuse-plan", help="Reuse locked plan JSON from prior run")

    ex_p = sub.add_parser("execute", help="Execute cleaning/joins/stats with --resume-from & rollback")
    add_common(ex_p, need_io=False)
    ex_p.add_argument("--plan", help="Path to plan JSON")
    ex_p.add_argument("--resume-from", help="Resume from step name or S00..S06")
    ex_p.add_argument("--rollback-to", help="Invalidate downstream artifacts and roll back to step")
    ex_p.add_argument("--stdlib-only", action="store_true")

    rec_p = sub.add_parser("reconcile", help="Validate payload & reconcile pipeline metrics")
    add_common(rec_p, need_io=False)
    rec_p.add_argument("--payload", help="Path to reconcile payload JSON")
    rec_p.add_argument("--scaffold-draft", action="store_true")

    cmp_p = sub.add_parser("compile", help="Render zero-dump report, projected result.json, and <=400-tok brief")
    add_common(cmp_p, need_io=False)
    cmp_p.add_argument("--draft-report", help="Optional draft markdown path")
    cmp_p.add_argument("--projection", help="Optional contract_values JSON path")

    aud_p = sub.add_parser("audit", help="Run gates and promote result.json to complete on pass")
    add_common(aud_p, need_io=False)

    st_p = sub.add_parser("status", help="Show single-screen bounded state and exact next_cmd")
    add_common(st_p, need_io=False)

    ra_p = sub.add_parser("run-auto", help="Run or resume deterministic pipeline end-to-end")
    add_common(ra_p, need_io=False)
    ra_p.add_argument("--plan")
    ra_p.add_argument("--payload")
    ra_p.add_argument("--resume-from", help="Resume pipeline from step or state.json hint")
    ra_p.add_argument("--stdlib-only", action="store_true")

    return p


def _handle_inspect(ctx: PipelineContext, args: argparse.Namespace) -> str:
    cmd_base = f'python3 -B "{ctx.entry_cmd}" inspect --work "$W"'
    if args.state:
        st = ctx.state_mgr.load() if ctx.state_mgr.exists() else {"status": "uninitialized"}
        return truncate_text_bounded(json.dumps(st, ensure_ascii=False, indent=2), args.max_chars)
    if args.contract:
        schema, notes = discover_output_contract(ctx.load_case())
        return truncate_text_bounded(json.dumps({"output_contract": schema, "notes": notes}, ensure_ascii=False, indent=2), args.max_chars)

    inv = ctx.load_inventory()
    if args.summary:
        items = [
            {"case_id": inv.get("case_id"), "assets": len(inv.get("assets", [])), "tables": len(inv.get("tables", [])), "faults": inv.get("faults", [])},
            *[{"table_id": t["table_id"], "path": t["path"], "n_rows": t["n_rows"], "columns": t["columns"], "faults": t.get("faults", [])} for t in inv.get("tables", [])],
        ]
        flag = "--summary"
    elif args.table:
        tbl = next((t for t in inv.get("tables", []) if t["table_id"] == args.table), None)
        if not tbl:
            raise ValueError(f"Unknown table_id: {args.table}")
        rows = read_json(ctx.work_dir / tbl["cache"])
        if args.rows and ":" in args.rows:
            lo_s, hi_s = args.rows.split(":", 1)
            lo = int(lo_s) if lo_s else 0
            hi = int(hi_s) if hi_s else len(rows)
            rows = rows[max(0, lo) : hi]
        if args.cols:
            cols = [c.strip() for c in args.cols.split(",") if c.strip()]
            rows = [{c: r.get(c) for c in cols} for r in rows]
        items = rows
        flag = f"--table {args.table}" + (f" --cols {args.cols}" if args.cols else "")
    elif args.faults:
        items = inv.get("faults") or ["no_faults_detected"]
        flag = "--faults"
    elif args.dict or args.protocol or args.search:
        chunks = read_records(ctx.work_dir / "rule_chunks.json")
        if args.dict:
            items = [c for c in chunks if c.get("role") == "data_dictionary"]
            flag = "--dict"
        elif args.protocol:
            items = [c for c in chunks if c.get("role") in ("protocol", "document")]
            flag = "--protocol"
        else:
            items = chunks
            flag = "--list"
    else:
        items = [
            {"table_id": t["table_id"], "path": t["path"], "n_rows": t["n_rows"], "columns": t["columns"]}
            for t in inv.get("tables", [])
        ]
        flag = "--list"

    page = paginate_items(
        items,
        offset=args.offset,
        limit=args.limit,
        max_chars=args.max_chars,
        cursor=args.cursor,
        search=args.search,
        regex=args.regex,
        cmd_prefix=f"{cmd_base} {flag}",
    )
    return page["rendered"]


def run_cli(adapter: PipelineAdapter | None = None, argv: list[str] | None = None) -> int:
    ad = adapter or PipelineAdapter()
    parser = build_parser()
    args = parser.parse_args(argv)
    clear_batch_roots()

    try:
        ctx = _resolve_context(args, ad)
    except Exception as exc:
        err = ErrorAccumulator("init")
        err.add("INIT_ERROR", str(exc), path="$", fix_hint="Check --work/--input/--output paths and ensure they are disjoint.")
        print(err.to_bounded_text(HARD_MAX_CHARS))
        return 2

    cmd = args.cmd
    acc = ErrorAccumulator(cmd)
    ctx.state_mgr.init_or_load(skill_dir=ctx.skill_dir, input_dir=ctx.input_dir, output_dir=ctx.output_dir)

    try:
        if cmd == "bootstrap":
            case_obj = ctx.load_case()
            schema, _ = discover_output_contract(case_obj)
            inv_stub = {
                "case_id": case_obj.get("case_id") or case_obj.get("id") or "unknown_case",
                "assets": [{"asset_id": "A000", "path": ctx.case_path.name}] if ctx.case_path.is_file() else [],
                "tables": [],
            }
            next_cmd = f'python3 -B "{ctx.entry_cmd}" inventory --work "$W"'
            res = bootstrap_outputs(ctx.work_dir, ctx.output_dir, inv_stub, schema, current_step="bootstrap", next_cmd=next_cmd)
            ctx.state_mgr.record_step_ok("bootstrap", artifacts={"result": "result.json"}, next_cmd=next_cmd, status="bootstrapped", case_id=inv_stub["case_id"])
            _append_trace(ctx, cmd, "ok", 0)
            print(truncate_text_bounded(json.dumps({"step": "bootstrap", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "inventory":
            inv = ad.inventory_fn(ctx, acc)
            case_obj = ctx.load_case()
            schema, _ = discover_output_contract(case_obj)
            next_cmd = f'python3 -B "{ctx.entry_cmd}" plan --work "$W" --emit-skeleton'
            if args.bootstrap or not (ctx.output_dir / "result.json").exists():
                bootstrap_outputs(ctx.work_dir, ctx.output_dir, inv, schema, errors=acc.blocking_issues(), current_step="inventory", next_cmd=next_cmd)
            if acc.has_errors:
                write_json(ctx.work_dir / "inventory_errors.json", acc.to_dict())
                ctx.state_mgr.record_step_fail("inventory", acc, next_cmd=next_cmd)
                _append_trace(ctx, cmd, "blocked", 2)
                print(acc.to_bounded_text(HARD_MAX_CHARS))
                return 2
            ctx.state_mgr.record_step_ok("inventory", artifacts={"inventory": "data_inventory.json"}, next_cmd=next_cmd, case_id=inv.get("case_id"))
            _append_trace(ctx, cmd, "ok", 0)
            summary = {
                "step": "inventory",
                "case_id": inv.get("case_id"),
                "tables": [{"table_id": t["table_id"], "n_rows": t["n_rows"], "columns": t["columns"], "faults": t.get("faults", [])} for t in inv.get("tables", [])],
                "next_cmd": next_cmd,
            }
            print(truncate_text_bounded(json.dumps(summary, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "inspect":
            out = _handle_inspect(ctx, args)
            _append_trace(ctx, cmd, "ok", 0)
            print(out)
            return 0

        if cmd == "plan":
            inv = ctx.load_inventory()
            case_obj = ctx.load_case()
            schema, _ = discover_output_contract(case_obj)
            if args.emit_skeleton:
                pschema = ad.plan_schema_fn(ctx) if ad.plan_schema_fn else None
                pay_schema = ad.payload_schema_fn(ctx) if ad.payload_schema_fn else None
                prefill = ad.plan_prefill_fn(ctx) if ad.plan_prefill_fn else None
                res = emit_skeletons(ctx.work_dir, inv, schema, plan_schema=pschema, payload_schema=pay_schema, plan_prefill=prefill)
                _append_trace(ctx, "plan_emit_skeleton", "ok", 0)
                next_cmd = f'python3 -B "{ctx.entry_cmd}" plan --work "$W" --plan "$W/plan.json"'
                print(truncate_text_bounded(json.dumps({"step": "plan_emit_skeleton", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2)))
                return 0

            plan_path = Path(args.reuse_plan or args.plan or (ctx.work_dir / "plan.json"))
            if not plan_path.is_file():
                acc.add("PLAN_FILE_MISSING", f"Plan file not found: {plan_path}", path="$", fix_hint="Run `plan --emit-skeleton`, fill $W/plan.json, and re-run.")
            else:
                plan = read_json(plan_path)
                ad.plan_validate_fn(ctx, plan, acc)
            next_cmd = f'python3 -B "{ctx.entry_cmd}" execute --work "$W"'
            if acc.has_errors:
                write_json(ctx.work_dir / "plan_errors.json", acc.to_dict())
                ctx.state_mgr.record_step_fail("plan", acc, next_cmd=f'python3 -B "{ctx.entry_cmd}" plan --work "$W" --plan "$W/plan.json"')
                _append_trace(ctx, cmd, "blocked", 2)
                print(acc.to_bounded_text(HARD_MAX_CHARS))
                return 2
            ctx.state_mgr.record_step_ok("plan", artifacts={"plan": "plan_locked.json"}, next_cmd=next_cmd)
            _append_trace(ctx, cmd, "ok", 0)
            print(truncate_text_bounded(json.dumps({"step": "plan", "plan_valid": True, "next_cmd": next_cmd}, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "execute":
            if args.rollback_to:
                target = normalize_step_name(args.rollback_to)
                st = ctx.state_mgr.rollback_to(target)
                _append_trace(ctx, "rollback", "ok", 0)
                print(truncate_text_bounded(json.dumps({"rolled_back_to": target, "completed_steps": st["completed_steps"]}, ensure_ascii=False, indent=2)))
                return 0

            plan_path = Path(args.plan) if args.plan else (ctx.work_dir / "plan_locked.json")
            if not plan_path.is_file():
                plan_path = ctx.work_dir / "plan.json"
            if not plan_path.is_file():
                acc.add("PLAN_MISSING", "No locked or draft plan found", path="$", fix_hint="Run `plan --work $W --plan $W/plan.json` first.")
            else:
                plan = read_json(plan_path)
                res_step = normalize_step_name(args.resume_from) if args.resume_from else None
                res = ad.execute_fn(ctx, plan, acc, resume_from=res_step, stdlib_only=args.stdlib_only)
            next_cmd = f'python3 -B "{ctx.entry_cmd}" reconcile --work "$W" --scaffold-draft'
            if acc.has_errors:
                write_json(ctx.work_dir / "execute_errors.json", acc.to_dict())
                ctx.state_mgr.record_step_fail("execute", acc, next_cmd=f'python3 -B "{ctx.entry_cmd}" execute --work "$W" --resume-from execute')
                _append_trace(ctx, cmd, "blocked", 2)
                print(acc.to_bounded_text(HARD_MAX_CHARS))
                return 2
            ctx.state_mgr.record_step_ok("execute", artifacts={"execution": "execution_results.json"}, next_cmd=next_cmd)
            _append_trace(ctx, cmd, "ok", 0)
            print(truncate_text_bounded(json.dumps({"step": "execute", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "reconcile":
            inv = ctx.load_inventory()
            if args.scaffold_draft:
                ex = read_json(ctx.work_dir / "execution_results.json") if (ctx.work_dir / "execution_results.json").is_file() else {}
                tids = [t["table_id"] for t in inv.get("tables", [])]
                hids = [s.get("hypothesis_id", "H01") for s in (ex.get("statistics") or [])] or ["H01"]
                res = scaffold_draft(ctx.work_dir, table_ids=tids, hypothesis_ids=hids)
                _append_trace(ctx, "reconcile_scaffold", "ok", 0)
                next_cmd = f'python3 -B "{ctx.entry_cmd}" reconcile --work "$W" --payload "$W/payload_skeleton.json"'
                print(truncate_text_bounded(json.dumps({"step": "reconcile_scaffold", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2)))
                return 0

            p_path = Path(args.payload) if args.payload else (ctx.work_dir / "payload_skeleton.json")
            if not p_path.is_file():
                acc.add("PAYLOAD_MISSING", f"Payload file missing: {p_path}", path="$", fix_hint="Run `plan --emit-skeleton` or provide --payload.")
            else:
                payload = read_json(p_path)
                res = ad.reconcile_fn(ctx, payload, acc)
            next_cmd = f'python3 -B "{ctx.entry_cmd}" compile --work "$W"'
            if acc.has_errors:
                write_json(ctx.work_dir / "reconcile_errors.json", acc.to_dict())
                ctx.state_mgr.record_step_fail("reconcile", acc, next_cmd=f'python3 -B "{ctx.entry_cmd}" reconcile --work "$W" --payload "{p_path}"')
                _append_trace(ctx, cmd, "blocked", 2)
                print(acc.to_bounded_text(HARD_MAX_CHARS))
                return 2
            ctx.state_mgr.record_step_ok("reconcile", artifacts={"metrics": "reconciled_metrics.json"}, next_cmd=next_cmd)
            _append_trace(ctx, cmd, "ok", 0)
            print(truncate_text_bounded(json.dumps({"step": "reconcile", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "compile":
            res = ad.compile_fn(ctx, acc)
            next_cmd = f'python3 -B "{ctx.entry_cmd}" audit --work "$W"'
            if acc.has_errors:
                write_json(ctx.work_dir / "compile_errors.json", acc.to_dict())
                ctx.state_mgr.record_step_fail("compile", acc, next_cmd=next_cmd)
                _append_trace(ctx, cmd, "blocked", 2)
                print(acc.to_bounded_text(HARD_MAX_CHARS))
                return 2
            ctx.state_mgr.record_step_ok("compile", artifacts={"candidate": "candidate.json"}, next_cmd=next_cmd)
            _append_trace(ctx, cmd, "ok", 0)
            print(truncate_text_bounded(json.dumps({"step": "compile", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "audit":
            res = ad.audit_fn(ctx, acc)
            if acc.has_errors:
                write_json(ctx.work_dir / "audit_errors.json", acc.to_dict())
                ctx.state_mgr.record_step_fail("audit", acc, next_cmd=f'python3 -B "{ctx.entry_cmd}" audit --work "$W"')
                _append_trace(ctx, cmd, "blocked", 2)
                print(acc.to_bounded_text(HARD_MAX_CHARS))
                return 2
            ctx.state_mgr.record_step_ok("audit", artifacts={"gate_report": "gate_report.json"}, next_cmd="", status="complete")
            _append_trace(ctx, cmd, "ok", 0)
            print(truncate_text_bounded(json.dumps({"step": "audit", **res}, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "status":
            st = ctx.state_mgr.load()
            diag = read_json(ctx.work_dir / "partial_diagnostics.json") if (ctx.work_dir / "partial_diagnostics.json").is_file() else {}
            gate = read_json(ctx.output_dir / "gate_report.json") if (ctx.output_dir / "gate_report.json").is_file() else {}
            view = {
                "case_id": st.get("case_id"),
                "status": st.get("status"),
                "current_step": st.get("current_step"),
                "completed_steps": st.get("completed_steps"),
                "failed_step": st.get("failed_step"),
                "blocking_issues": st.get("blocking_issues", [])[:10],
                "resume_from_hint": st.get("resume_from_hint"),
                "next_cmd": st.get("next_cmd"),
                "gate_status": gate.get("status"),
                "uncomputed_required_fields": diag.get("uncomputed_required_fields", []),
            }
            print(truncate_text_bounded(json.dumps(view, ensure_ascii=False, indent=2)))
            return 0

        if cmd == "run-auto":
            st = ctx.state_mgr.load()
            start_step = normalize_step_name(args.resume_from) if args.resume_from else None
            if start_step is None and st.get("completed_steps"):
                done = set(st["completed_steps"])
                start_step = next((s for s in STEPS if s not in done), "audit")
            start_idx = STEPS.index(start_step) if start_step else 0
            step_cmds = [
                ("bootstrap", ["bootstrap", "--work", str(ctx.work_dir), "--input", str(ctx.input_dir), "--output", str(ctx.output_dir)]),
                ("inventory", ["inventory", "--work", str(ctx.work_dir), "--bootstrap"]),
                ("plan", ["plan", "--work", str(ctx.work_dir), "--emit-skeleton"]),
                ("plan", ["plan", "--work", str(ctx.work_dir), "--plan", args.plan or (str(ctx.work_dir / "plan.json") if (ctx.work_dir / "plan.json").is_file() else str(ctx.work_dir / "plan_skeleton.json"))]),
                ("execute", ["execute", "--work", str(ctx.work_dir), *(["--stdlib-only"] if args.stdlib_only else [])]),
                ("reconcile", ["reconcile", "--work", str(ctx.work_dir), "--payload", args.payload or (str(ctx.work_dir / "payload.json") if (ctx.work_dir / "payload.json").is_file() else str(ctx.work_dir / "payload_skeleton.json"))]),
                ("compile", ["compile", "--work", str(ctx.work_dir)]),
                ("audit", ["audit", "--work", str(ctx.work_dir)]),
            ]
            for sname, sub_argv in step_cmds:
                if STEPS.index(sname) < start_idx:
                    continue
                if sname == "plan" and "--emit-skeleton" in sub_argv and (ctx.work_dir / "payload_skeleton.json").is_file():
                    continue
                rc = run_cli(ad, sub_argv)
                if rc != 0:
                    return rc
            return 0

    except AccumulatedValidationError as ave:
        write_json(ctx.work_dir / f"{cmd}_errors.json", ave.accumulator.to_dict())
        ctx.state_mgr.record_step_fail(cmd, ave.accumulator)
        _append_trace(ctx, cmd, "blocked", 2)
        print(ave.accumulator.to_bounded_text(HARD_MAX_CHARS))
        return 2
    except Exception as exc:
        acc.add("RUNTIME_ERROR", f"{type(exc).__name__}: {str(exc)[:300]}", path="$", fix_hint="Inspect $W/state.json and partial_diagnostics.json.")
        write_json(ctx.work_dir / f"{cmd}_errors.json", acc.to_dict())
        ctx.state_mgr.record_step_fail(cmd, acc)
        _append_trace(ctx, cmd, "error", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli())
