"""Unified JSON Schema 2020-12 engine: discovery, validation, closed projection, and placeholders."""

from __future__ import annotations

import json
import re
from decimal import Decimal as D
from typing import Any

from .bounded_io import canon_dump, require
from .error_accumulator import ErrorAccumulator

WRAPS = (
    "schema",
    "json_schema",
    "output_schema",
    "result_schema",
    "result_json",
    "response_schema",
    "result_json_schema",
)

TYPES: dict[str, Any] = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "null": type(None),
}

KEYS = set(
    "type properties required enum const nullable anyOf oneOf allOf not if then else "
    "items prefixItems contains minContains maxContains uniqueItems additionalProperties "
    "unevaluatedProperties unevaluatedItems patternProperties dependentRequired dependentSchemas "
    "propertyNames minProperties maxProperties $schema $defs definitions $ref pattern multipleOf "
    "minimum maximum exclusiveMinimum exclusiveMaximum minItems maxItems minLength maxLength "
    "title default description examples format".split()
)

DEFAULT_FALLBACK_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["case_id", "status", "summary", "statistics", "sources", "uncertainty", "change_records"],
    "properties": {
        "case_id": {"type": ["string", "null"]},
        "status": {"type": "string", "enum": ["complete", "partial"]},
        "summary": {"type": "object"},
        "statistics": {"type": ["object", "array"]},
        "sources": {"type": "array"},
        "uncertainty": {"type": "array", "items": {"type": "string"}},
        "change_records": {"type": "array"},
    },
    "additionalProperties": True,
}


def _as_dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _as_list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _json_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def discover_output_contract(
    case_obj: dict[str, Any],
    notes: list[str] | None = None,
    fallback_schema: dict[str, Any] | None = None,
) -> tuple[Any, list[str]]:
    """Unwrap case.json output_contract across wrappers, stringified JSON, bool schemas, or shorthands."""
    v: Any = _as_dict(case_obj).get("output_contract")
    out_notes: list[str] = list(notes) if notes is not None else []
    for _ in range(16):
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                break
        if isinstance(v, bool):
            return v, out_notes
        if not isinstance(v, dict) or not v:
            break
        inner = None
        for k in WRAPS:
            x = v.get(k)
            if isinstance(x, str) and x.lstrip().startswith("{"):
                try:
                    x = json.loads(x)
                except ValueError:
                    continue
            if isinstance(x, bool):
                inner = x
                break
            if isinstance(x, dict) and set(x) & (
                (KEYS - {"title", "description", "default", "examples", "format"}) | set(WRAPS)
            ):
                inner = x
                break
        if inner is not None:
            if isinstance(inner, bool):
                return inner, out_notes
            outer = v
            v = {**{k: v[k] for k in ("$defs", "definitions") if k in v}, **inner}
            for k in ("$defs", "definitions"):
                if k in inner:
                    v[k] = {**_as_dict(outer.get(k)), **_as_dict(inner[k])}
            continue
        if set(v) == {"result_json"} and v["result_json"] == "result.json":
            break
        ty = v.get("type")
        if (
            "properties" in v
            or "$ref" in v
            or "additionalProperties" in v
            or "unevaluatedProperties" in v
            or "required" in v
            or ty == "object"
            or (isinstance(ty, list) and "object" in ty)
            or "anyOf" in v
            or "oneOf" in v
            or "allOf" in v
            or "if" in v
        ):
            if "text_spec" in v:
                out_notes.append("text_spec: review original instructions")
            return v, out_notes
        props: dict[str, Any] = {}
        for k, t in v.items():
            if isinstance(t, str) and t in TYPES:
                props[k] = {"type": t}
            elif isinstance(t, list) and t and all(isinstance(x, str) and x in TYPES for x in t):
                props[k] = {"type": list(t)}
        if props:
            return (
                {"type": "object", "properties": props, "required": _as_list(v.get("required"))},
                out_notes,
            )
        break
    if v:
        out_notes.append("text_spec: review original instructions")
    return (fallback_schema if fallback_schema is not None else DEFAULT_FALLBACK_SCHEMA), out_notes


contract = discover_output_contract


def deref(s: Any, root: Any, seen: set[str] | None = None) -> Any:
    """Resolve JSON Pointer $ref (including '#' and sibling keyword combinations)."""
    seen_refs = set() if seen is None else set(seen)
    while isinstance(s, dict) and "$ref" in s:
        ref = s["$ref"]
        require(
            isinstance(ref, str) and (ref == "#" or ref.startswith("#/")) and ref not in seen_refs,
            f"unsupported or cyclic $ref: {ref}",
        )
        seen_refs.add(ref)
        item = root
        if ref != "#":
            for part in ref[2:].split("/"):
                token = part.replace("~1", "/").replace("~0", "~")
                item = item[int(token)] if isinstance(item, list) else item[token]
        siblings = {k: v for k, v in s.items() if k != "$ref"}
        if siblings:
            siblings["allOf"] = [item, *_as_list(siblings.get("allOf"))]
            return siblings
        s = item
    return s


resolve_spec = deref


def _err(code: str, path: str, message: str, fix_hint: str) -> dict[str, str]:
    return {"code": code, "path": path, "message": message, "fix_hint": fix_hint}


def validate_against_contract(
    value: Any,
    schema: Any,
    notes: list[str] | None = None,
    *,
    root_schema: Any = None,
    accumulator: ErrorAccumulator | None = None,
    return_details: bool = False,
) -> list[Any]:
    """Validate instance against JSON Schema Draft 2020-12 (+ OpenAPI nullable) with exact annotations."""
    root = schema if root_schema is None else root_schema

    def validate_ann(v: Any, raw_s: Any, path: str, depth: int = 0) -> tuple[list[dict[str, str]], set[str], set[int]]:
        if depth > 128:
            return [_err("SCHEMA_DEPTH", path, f"{path} max depth exceeded", "Simplify recursive structure.")], set(), set()
        s = deref(raw_s, root)
        if isinstance(s, bool):
            if s:
                return [], set(), set()
            return [
                _err(
                    "SCHEMA_PROHIBITED",
                    path,
                    f"{path} prohibited",
                    f"Remove disallowed entry at {path} or satisfy an allowed branch.",
                )
            ], set(), set()
        if notes is not None:
            for k in sorted(set(s) - KEYS):
                tag = "annotation " + k
                if tag not in notes:
                    notes.append(tag)
        if v is None and s.get("nullable") and ("enum" not in s or None in _as_list(s.get("enum"))) and ("const" not in s or s.get("const") is None):
            return [], set(), set()

        errors: list[dict[str, str]] = []
        eval_props: set[str] = set()
        eval_items: set[int] = set()

        if "allOf" in s:
            all_ok = True
            branch_msgs: list[str] = []
            for b in s["allOf"]:
                be, bp, bi = validate_ann(v, b, path, depth + 1)
                if be:
                    all_ok = False
                    branch_msgs.append(be[0]["message"])
                else:
                    eval_props |= bp
                    eval_items |= bi
            if not all_ok:
                errors.append(
                    _err(
                        "SCHEMA_ALLOF",
                        path,
                        f"{path} allOf",
                        "Satisfy all allOf subconstraints: " + "; ".join(branch_msgs[:3]),
                    )
                )

        if "anyOf" in s:
            passing = []
            branch_msgs = []
            for b in s["anyOf"]:
                be, bp, bi = validate_ann(v, b, path, depth + 1)
                if not be:
                    passing.append((bp, bi))
                else:
                    branch_msgs.append(be[0]["message"])
            if not passing:
                errors.append(
                    _err(
                        "SCHEMA_ANYOF",
                        path,
                        f"{path} anyOf",
                        "Match at least one anyOf branch: " + "; ".join(branch_msgs[:3]),
                    )
                )
            else:
                for bp, bi in passing:
                    eval_props |= bp
                    eval_items |= bi

        if "oneOf" in s:
            passing = []
            branch_msgs = []
            for b in s["oneOf"]:
                be, bp, bi = validate_ann(v, b, path, depth + 1)
                if not be:
                    passing.append((bp, bi))
                else:
                    branch_msgs.append(be[0]["message"])
            if len(passing) != 1:
                errors.append(
                    _err(
                        "SCHEMA_ONEOF",
                        path,
                        f"{path} oneOf",
                        f"Matched {len(passing)}/{len(s['oneOf'])} oneOf branches (must match exactly 1). "
                        + ("Reasons: " + "; ".join(branch_msgs[:3]) if branch_msgs else "Disambiguate keys across branches."),
                    )
                )
            else:
                eval_props |= passing[0][0]
                eval_items |= passing[0][1]

        if "not" in s:
            ne, _, _ = validate_ann(v, s["not"], path, depth + 1)
            if not ne:
                errors.append(
                    _err(
                        "SCHEMA_NOT",
                        path,
                        f"{path} not",
                        f"Adjust value at {path} so it does NOT satisfy the excluded subschema.",
                    )
                )

        if "if" in s:
            if_err, if_bp, if_bi = validate_ann(v, s["if"], path, depth + 1)
            if not if_err:
                eval_props |= if_bp
                eval_items |= if_bi
                if "then" in s:
                    te, tp, ti = validate_ann(v, s["then"], path, depth + 1)
                    errors.extend(te)
                    if not te:
                        eval_props |= tp
                        eval_items |= ti
            elif "else" in s:
                ee, ep, ei = validate_ann(v, s["else"], path, depth + 1)
                errors.extend(ee)
                if not ee:
                    eval_props |= ep
                    eval_items |= ei

        if "enum" in s and not any(_json_equal(v, x) for x in s["enum"]):
            errors.append(
                _err(
                    "SCHEMA_ENUM",
                    path,
                    f"{path} enum/const",
                    f"Use one of allowed enum values: {s['enum'][:8]}",
                )
            )
        if "const" in s and not _json_equal(v, s["const"]):
            errors.append(
                _err(
                    "SCHEMA_CONST",
                    path,
                    f"{path} enum/const",
                    f"Value at {path} must equal exact const {s['const']!r}",
                )
            )

        ty = s.get("type")
        if ty:
            ty_list = ty if isinstance(ty, list) else [ty]
            if not any(
                t in TYPES
                and isinstance(v, TYPES[t])
                and not (isinstance(v, bool) and t in ("number", "integer"))
                for t in ty_list
            ):
                errors.append(
                    _err(
                        "SCHEMA_TYPE",
                        path,
                        f"{path} type",
                        f"Expected type {ty!r} at {path}, got {type(v).__name__}.",
                    )
                )

        if isinstance(v, dict):
            props = _as_dict(s.get("properties"))
            pats = [(re.compile(pat), sub) for pat, sub in _as_dict(s.get("patternProperties")).items()]
            for k in _as_list(s.get("required")):
                if k not in v:
                    errors.append(
                        _err(
                            "SCHEMA_REQUIRED",
                            f"{path}.{k}",
                            f"{path}.{k} required",
                            f"Provide required field '{k}' under {path}.",
                        )
                    )
            for k, reqs in _as_dict(s.get("dependentRequired")).items():
                if k in v:
                    for r in _as_list(reqs):
                        if r not in v:
                            errors.append(
                                _err(
                                    "SCHEMA_DEP_REQUIRED",
                                    f"{path}.{r}",
                                    f"{path}.{r} required",
                                    f"Because '{k}' is present, provide dependent field '{r}'.",
                                )
                            )
            for k, dep_sub in _as_dict(s.get("dependentSchemas")).items():
                if k in v:
                    de, dp, di = validate_ann(v, dep_sub, path, depth + 1)
                    errors.extend(de)
                    if not de:
                        eval_props |= dp
                        eval_items |= di
            if "propertyNames" in s:
                for k in v:
                    pne, _, _ = validate_ann(k, s["propertyNames"], f"{path}.<key:{k}>", depth + 1)
                    errors.extend(pne)
            if isinstance(s.get("minProperties"), int) and len(v) < s["minProperties"]:
                errors.append(
                    _err(
                        "SCHEMA_MIN_PROPS",
                        path,
                        f"{path} minProperties",
                        f"Object at {path} requires at least {s['minProperties']} properties.",
                    )
                )
            if isinstance(s.get("maxProperties"), int) and len(v) > s["maxProperties"]:
                errors.append(
                    _err(
                        "SCHEMA_MAX_PROPS",
                        path,
                        f"{path} maxProperties",
                        f"Object at {path} allows at most {s['maxProperties']} properties.",
                    )
                )
            for k, x in v.items():
                matched_pats = [sub for rx, sub in pats if rx.search(k)]
                if k in props:
                    eval_props.add(k)
                    errors.extend(validate_ann(x, props[k], f"{path}.{k}", depth + 1)[0])
                for psub in matched_pats:
                    eval_props.add(k)
                    errors.extend(validate_ann(x, psub, f"{path}.{k}", depth + 1)[0])
                if k not in props and not matched_pats and "additionalProperties" in s:
                    eval_props.add(k)
                    child_s = s["additionalProperties"]
                    if child_s is not True:
                        errors.extend(validate_ann(x, child_s, f"{path}.{k}", depth + 1)[0])
            if "unevaluatedProperties" in s:
                uprop = s["unevaluatedProperties"]
                for k in list(v):
                    if k not in eval_props:
                        eval_props.add(k)
                        if uprop is not True:
                            errors.extend(validate_ann(v[k], uprop, f"{path}.{k}", depth + 1)[0])

        elif isinstance(v, list):
            prefix = _as_list(s.get("prefixItems"))
            for idx, psub in enumerate(prefix):
                if idx < len(v):
                    eval_items.add(idx)
                    errors.extend(validate_ann(v[idx], psub, f"{path}[{idx}]", depth + 1)[0])
            if "items" in s:
                for idx in range(len(prefix), len(v)):
                    eval_items.add(idx)
                    errors.extend(validate_ann(v[idx], s["items"], f"{path}[{idx}]", depth + 1)[0])
            if "contains" in s:
                matched_indices: list[int] = []
                for idx, item in enumerate(v):
                    ce, _, _ = validate_ann(item, s["contains"], f"{path}[{idx}]", depth + 1)
                    if not ce:
                        matched_indices.append(idx)
                min_c = s.get("minContains", 1)
                max_c = s.get("maxContains")
                c_ok = True
                if isinstance(min_c, int) and len(matched_indices) < min_c:
                    c_ok = False
                    errors.append(
                        _err(
                            "SCHEMA_MIN_CONTAINS",
                            path,
                            f"{path} minContains",
                            f"Array at {path} requires at least {min_c} matching item(s).",
                        )
                    )
                if isinstance(max_c, int) and len(matched_indices) > max_c:
                    c_ok = False
                    errors.append(
                        _err(
                            "SCHEMA_MAX_CONTAINS",
                            path,
                            f"{path} maxContains",
                            f"Array at {path} allows at most {max_c} matching item(s).",
                        )
                    )
                if c_ok:
                    eval_items.update(matched_indices)
            if "unevaluatedItems" in s:
                uitem = s["unevaluatedItems"]
                for idx in range(len(v)):
                    if idx not in eval_items:
                        eval_items.add(idx)
                        if uitem is not True:
                            errors.extend(validate_ann(v[idx], uitem, f"{path}[{idx}]", depth + 1)[0])
            if s.get("uniqueItems") is True:
                for idx in range(len(v)):
                    if any(_json_equal(v[idx], v[jdx]) for jdx in range(idx)):
                        errors.append(
                            _err(
                                "SCHEMA_UNIQUE_ITEMS",
                                path,
                                f"{path} uniqueItems",
                                f"Remove duplicate items in array {path}.",
                            )
                        )
                        break

        if isinstance(v, str) and s.get("pattern") and not re.search(s["pattern"], v):
            errors.append(
                _err(
                    "SCHEMA_PATTERN",
                    path,
                    f"{path} pattern",
                    f"String at {path} must match regex {s['pattern']!r}.",
                )
            )

        if isinstance(v, (str, list)) or (isinstance(v, (int, float)) and not isinstance(v, bool)):
            n = len(v) if isinstance(v, (str, list)) else v
            low, high = (
                ("minLength", "maxLength")
                if isinstance(v, str)
                else (("minItems", "maxItems") if isinstance(v, list) else ("minimum", "maximum"))
            )
            if (isinstance(s.get(low), (int, float)) and not isinstance(s.get(low), bool) and n < s[low]) or (
                isinstance(s.get(high), (int, float)) and not isinstance(s.get(high), bool) and n > s[high]
            ):
                errors.append(
                    _err(
                        "SCHEMA_BOUNDS",
                        path,
                        f"{path} bounds",
                        f"Value/length at {path} must be within [{s.get(low)}, {s.get(high)}].",
                    )
                )
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                exl, exh = s.get("exclusiveMinimum"), s.get("exclusiveMaximum")
                if isinstance(exl, (int, float)) and not isinstance(exl, bool) and v <= exl:
                    errors.append(_err("SCHEMA_EX_MIN", path, f"{path} exclusiveMinimum", f"Must be > {exl}"))
                if isinstance(exh, (int, float)) and not isinstance(exh, bool) and v >= exh:
                    errors.append(_err("SCHEMA_EX_MAX", path, f"{path} exclusiveMaximum", f"Must be < {exh}"))
                if exl is True and isinstance(s.get("minimum"), (int, float)) and v <= s["minimum"]:
                    errors.append(_err("SCHEMA_EX_MIN", path, f"{path} exclusiveMinimum", f"Must be > {s['minimum']}"))
                if exh is True and isinstance(s.get("maximum"), (int, float)) and v >= s["maximum"]:
                    errors.append(_err("SCHEMA_EX_MAX", path, f"{path} exclusiveMaximum", f"Must be < {s['maximum']}"))
                mult = s.get("multipleOf")
                if isinstance(mult, (int, float)) and not isinstance(mult, bool) and mult > 0:
                    try:
                        if (D(str(v)) / D(str(mult))) % 1 != 0:
                            errors.append(
                                _err("SCHEMA_MULTIPLE_OF", path, f"{path} multipleOf", f"Must be multiple of {mult}")
                            )
                    except (ArithmeticError, ValueError):
                        errors.append(
                            _err("SCHEMA_MULTIPLE_OF", path, f"{path} multipleOf", f"Must be multiple of {mult}")
                        )

        return errors, (set() if errors else eval_props), (set() if errors else eval_items)

    details = validate_ann(value, schema, "$")[0]
    if accumulator is not None and details:
        accumulator.extend_from_schema_errors(details)
    if return_details:
        return details
    return [d["message"] for d in details]


def schema_choices(spec: Any, root: Any, _seen: set[int] | None = None) -> list[list[dict[str, Any]]]:
    """Yield groups of simultaneous constraints at a single instance location."""
    node = deref(spec, root)
    if isinstance(node, bool):
        return [[]] if node else []
    node = _as_dict(node)
    seen = set() if _seen is None else set(_seen)
    if id(node) in seen:
        return [[]]
    seen.add(id(node))
    groups: list[list[dict[str, Any]]] = [[node]]
    for sub in node.get("allOf", []):
        groups = [a + b for a in groups for b in schema_choices(sub, root, seen)]
    for key in ("anyOf", "oneOf"):
        if key in node:
            groups = [
                a + b for a in groups for sub in node[key] for b in schema_choices(sub, root, seen)
            ]
    return groups


def prune_closed(value: Any, subschema: Any, root_schema: Any = None, _depth: int = 0) -> Any:
    """Project a value onto a contract schema, pruning keys rejected by closed objects or false schemas."""
    root = subschema if root_schema is None else root_schema
    if not isinstance(value, (dict, list)) or _depth > 64:
        return value

    def child(v: Any, specs: list[Any]) -> Any:
        specs = [s for s in specs if isinstance(s, dict) and s]
        if not specs:
            return v
        spec = specs[0] if len(specs) == 1 else {"allOf": specs}
        return prune_closed(v, spec, root, _depth + 1)

    def expand_conditional(group: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(value, dict):
            return group
        out = list(group)
        seen_ids = {id(s) for s in out}
        idx = 0
        while idx < len(out):
            s = out[idx]
            idx += 1
            extra: list[list[dict[str, Any]]] = []
            for dk, dsub in _as_dict(s.get("dependentSchemas")).items():
                if dk in value:
                    extra.extend(schema_choices(dsub, root))
            if "if" in s:
                if not validate_against_contract(value, s["if"], root_schema=root):
                    extra.extend(schema_choices(s["if"], root))
                    if "then" in s:
                        extra.extend(schema_choices(s["then"], root))
                elif "else" in s:
                    extra.extend(schema_choices(s["else"], root))
            for sub_grp in extra:
                for node in sub_grp:
                    if id(node) not in seen_ids:
                        seen_ids.add(id(node))
                        out.append(node)
        return out

    def project_group(group: list[dict[str, Any]]) -> Any:
        group = expand_conditional(group)
        if isinstance(value, list):
            out_list = []
            for idx, x in enumerate(value):
                item_specs: list[Any] = []
                evaluated = False
                for s in group:
                    pref = _as_list(s.get("prefixItems")) if "prefixItems" in s else []
                    if idx < len(pref):
                        evaluated = True
                        item_specs.append(pref[idx])
                    elif "items" in s:
                        evaluated = True
                        item_specs.append(s["items"])
                if any(deref(sp, root) is False for sp in item_specs):
                    break
                if not evaluated:
                    uneval_items = [s["unevaluatedItems"] for s in group if "unevaluatedItems" in s]
                    if any(deref(sp, root) is False for sp in uneval_items):
                        break
                    item_specs.extend(uneval_items)
                out_list.append(child(x, item_specs))
            return out_list

        result: dict[str, Any] = {}
        for key, x in value.items():
            key_specs: list[Any] = []
            prohibited = False
            any_evaluated = False
            for s in group:
                props = _as_dict(s.get("properties"))
                matched_pats = [
                    sub for pat, sub in _as_dict(s.get("patternProperties")).items() if re.search(pat, key)
                ]
                in_props = key in props
                if in_props:
                    any_evaluated = True
                    key_specs.append(props[key])
                for psub in matched_pats:
                    any_evaluated = True
                    key_specs.append(psub)
                if not in_props and not matched_pats and "additionalProperties" in s:
                    any_evaluated = True
                    add_sub = s["additionalProperties"]
                    if deref(add_sub, root) is False:
                        prohibited = True
                        break
                    key_specs.append(add_sub)
                if any(deref(sp, root) is False for sp in key_specs):
                    prohibited = True
                    break
            if prohibited:
                continue
            if not any_evaluated:
                uneval_subs = [s["unevaluatedProperties"] for s in group if "unevaluatedProperties" in s]
                if any(deref(sp, root) is False for sp in uneval_subs):
                    continue
                key_specs.extend(uneval_subs)
            result[key] = child(x, key_specs)
        return result

    def retained(x: Any) -> int:
        if isinstance(x, dict):
            return len(x) + sum(map(retained, x.values()))
        if isinstance(x, list):
            return sum(map(retained, x))
        return 0

    groups = schema_choices(subschema, root)
    if len(groups) <= 1:
        return project_group(groups[0]) if groups else value

    def rank(candidate: Any) -> tuple[int, int]:
        errs = validate_against_contract(candidate, subschema, root_schema=root)
        return -len(errs), retained(candidate)

    return max(map(project_group, groups), key=rank)


def property_specs(schema: Any, name: str):
    for group in schema_choices(schema, schema):
        # additionalProperties: false is scoped to its own subschema object;
        # unevaluatedProperties: false sees properties evaluated across the whole group.
        group_props = {p for s in group for p in s.get("properties", {})}
        group_pats = [pat for s in group for pat in s.get("patternProperties", {})]
        in_group_pat = any(re.search(pat, name) for pat in group_pats)
        if any(
            s.get("additionalProperties") is False
            and name not in s.get("properties", {})
            and not any(re.search(pat, name) for pat in s.get("patternProperties", {}))
            for s in group
        ):
            continue
        if any(s.get("unevaluatedProperties") is False for s in group) and name not in group_props and not in_group_pat:
            if not any(isinstance(s.get("additionalProperties"), dict) or s.get("additionalProperties") is True for s in group):
                continue
        subs: list[Any] = []
        for s in group:
            if name in s.get("properties", {}):
                subs.append(s["properties"][name])
            elif any(re.search(pat, name) for pat in s.get("patternProperties", {})):
                for pat, psub in s.get("patternProperties", {}).items():
                    if re.search(pat, name):
                        subs.append(psub)
            elif isinstance(s.get("additionalProperties"), (dict, bool)):
                subs.append(s["additionalProperties"])
            else:
                subs.append(True)
        if subs:
            yield {"allOf": subs} if len(subs) > 1 else subs[0]


def status_of(schema: Any, success: bool) -> str | None:
    specs = list(property_specs(schema, "status"))
    if not specs:
        return None
    words = (
        ("complete", "completed", "ok", "success", "succeeded", "done", "passed", "完成", "已完成")
        if success
        else (
            "partial",
            "incomplete",
            "partial_success",
            "in_progress",
            "degraded",
            "warning",
            "needs_review",
            "failed",
            "部分完成",
            "未完成",
        )
    )
    for spec in specs:
        for group in schema_choices(spec, schema):
            for s in group:
                for x in [*_as_list(s.get("enum")), s.get("const")]:
                    if str(x).lower() in words and not validate_against_contract(x, spec, root_schema=schema):
                        return x
    for word in words:
        if all(not validate_against_contract(word, spec, root_schema=schema) for spec in specs):
            return word
    return None


def with_status(obj: dict[str, Any], schema: Any, success: bool) -> dict[str, Any]:
    result = dict(obj)
    state = status_of(schema, success)
    if state is not None:
        result["status"] = state
    else:
        result.pop("status", None)
    return result


def downgrade(obj: dict[str, Any], schema: Any, errors: list[str]) -> dict[str, Any]:
    result = with_status(obj, schema, False)
    for k in ("uncertainty", "change_records"):
        if isinstance(result.get(k), list):
            result[k] = result[k] + ["blocking_issues " + str(e)[:250] for e in errors[:20]]
    return prune_closed(result, schema, schema)


def _placeholder_value(s: dict[str, Any], root: Any, _depth: int) -> Any:
    if "enum" in s and _as_list(s["enum"]):
        return s["enum"][0]
    if "const" in s:
        return s["const"]
    ty = s.get("type")
    types = ty if isinstance(ty, list) else [ty] if ty else []
    if not types:
        if _as_dict(s.get("properties")) or "required" in s or "additionalProperties" in s:
            types = ["object"]
        elif "items" in s:
            types = ["array"]
        else:
            return None
    if "null" in types or s.get("nullable"):
        return None
    kind = next(
        (t for t in ("object", "array", "string", "integer", "number", "boolean") if t in types),
        types[0],
    )
    if kind == "object":
        props = _as_dict(s.get("properties"))
        return {
            k: build_schema_placeholder(props.get(k, s.get("additionalProperties", True)), root, _depth + 1)
            for k in _as_list(s.get("required"))
        }
    if kind == "array":
        return [
            build_schema_placeholder(s.get("items", True), root, _depth + 1)
            for _ in range(s.get("minItems") or 0)
        ]
    if kind == "string":
        text = "pending"
        low, high = s.get("minLength"), s.get("maxLength")
        if isinstance(low, int) and len(text) < low:
            text = text.ljust(low, "_")
        if isinstance(high, int):
            text = text[:high]
        return text
    if kind == "boolean":
        return False
    if kind in ("integer", "number"):
        value: int | float = 0
        low, high = s.get("minimum"), s.get("maximum")
        exl, exh = s.get("exclusiveMinimum"), s.get("exclusiveMaximum")
        if isinstance(low, (int, float)) and not isinstance(low, bool) and value < low:
            value = low
        if isinstance(exl, (int, float)) and not isinstance(exl, bool) and value <= exl:
            value = exl + 1
        if exl is True and isinstance(low, (int, float)) and value <= low:
            value = low + 1
        if isinstance(high, (int, float)) and not isinstance(high, bool) and value > high:
            value = high
        if isinstance(exh, (int, float)) and not isinstance(exh, bool) and value >= exh:
            value = exh - 1
        if exh is True and isinstance(high, (int, float)) and value >= high:
            value = high - 1
        return int(value) if kind == "integer" else value
    return None


def build_schema_placeholder(spec: Any, root: Any, _depth: int = 0) -> Any:
    """Structural placeholder for required-but-uncomputed fields; never claims real results."""
    if _depth > 32:
        return None
    for group in schema_choices(spec, root):
        merged: dict[str, Any] = {}
        for s in group:
            for k, v in s.items():
                if k == "properties":
                    merged.setdefault("properties", {}).update(_as_dict(v))
                elif k == "required":
                    merged["required"] = sorted(set(merged.get("required", [])) | set(_as_list(v)))
                else:
                    merged.setdefault(k, v)
        value = _placeholder_value(merged, root, _depth)
        if not validate_against_contract(value, spec, root_schema=root):
            return value
    return None
