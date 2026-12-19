"""Bounded I/O, safe boundary guards, pagination (<=4096 tokens), and <=400-token brief compiler."""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

HARD_MAX_CHARS = 3200
HARD_MAX_TOKENS = 4096
BRIEF_MAX_TOKENS = 400
BRIEF_MAX_CHARS = 2400
MAX_PAGE_LIMIT = 50

_BATCH_ROOTS: set[Path] = set()
_TOKEN_RX = re.compile(r"[^\x00-\x7F]|[A-Za-z0-9]{1,3}|[^\sA-Za-z0-9]")


def set_batch_roots(*roots: Path) -> None:
    _BATCH_ROOTS.update(Path(r).resolve() for r in roots if r is not None)


def clear_batch_roots() -> None:
    _BATCH_ROOTS.clear()


def require(ok: Any, msg: str) -> None:
    if not ok:
        raise ValueError(msg)


def now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def canon_dump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def canon_digest(v: Any) -> str:
    raw = v if isinstance(v, bytes) else canon_dump(v).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def absolute(p: str | Path) -> Path:
    raw = Path(p).absolute()
    require(not raw.is_symlink(), f"symlink boundary: {raw}")
    require(".." not in raw.parts, f"unsafe parent traversal: {raw}")
    if _BATCH_ROOTS:
        for parent in raw.parents:
            if parent in _BATCH_ROOTS:
                require(not parent.is_symlink(), f"symlink boundary: {parent}")
                break
            if parent.is_symlink():
                base = parent.parent.resolve()
                require(
                    not any(base.is_relative_to(root) for root in _BATCH_ROOTS),
                    f"symlink boundary: {parent}",
                )
    return raw.resolve()


def safe_rel(rel: str) -> str:
    require(
        isinstance(rel, str)
        and bool(rel)
        and not re.search(r"(^/|\\|^[A-Za-z]:|[\x00])", rel)
        and all(t not in (".", "..", "") for t in rel.split("/")),
        f"unsafe relative path: {rel}",
    )
    return rel


def safe_boundary(root: str | Path, rel: str) -> Path:
    root_p = absolute(root)
    safe_rel(rel)
    cur = root_p
    for part in Path(rel).parts:
        cur = cur / part
        require(not cur.is_symlink(), f"symlink inside root: {cur}")
    resolved = cur.resolve()
    require(resolved.is_relative_to(root_p), f"path escapes root: {rel}")
    return resolved


def separate(*paths: Path) -> None:
    resolved = [absolute(p) for p in paths]
    for idx, a in enumerate(resolved):
        for jdx, b in enumerate(resolved):
            if idx != jdx:
                require(not a.is_relative_to(b), f"overlapping roots: {a} vs {b}")
    require(len(set(resolved)) == len(resolved), "duplicate root directory")


def readable(p: str | Path) -> Path:
    rp = absolute(p)
    st = rp.stat()
    require(stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o444), f"file unreadable: {rp}")
    return rp


def sha256_file(p: str | Path) -> str:
    h = hashlib.sha256()
    with readable(p).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def decode_text(data: bytes) -> tuple[str, str]:
    """Decode bytes cleanly across UTF-8-SIG, UTF-16 BOM, UTF-8, GB18030, and CP1252."""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    for enc in ("utf-8", "gb18030", "cp1252"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8-replace"


def mkdir_safe(p: str | Path) -> Path:
    rp = absolute(p)
    if not rp.exists():
        mkdir_safe(rp.parent)
        rp.mkdir(exist_ok=True)
        try:
            os.chmod(rp, 0o755)
        except OSError:
            pass
    return rp


@contextmanager
def atomic(p: str | Path):
    rp = absolute(p)
    require(not rp.is_relative_to(Path("/input")), "read-only /input cannot be written")
    mkdir_safe(rp.parent)
    fd, tmp = tempfile.mkstemp(dir=rp.parent, suffix=".tmp")
    os.close(fd)
    try:
        yield Path(tmp)
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, rp)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write_atomic(p: str | Path, v: Any) -> Path:
    rp = Path(p)
    with atomic(rp) as tmp:
        if isinstance(v, bytes):
            tmp.write_bytes(v)
        elif isinstance(v, str):
            tmp.write_text(v, encoding="utf-8")
        else:
            tmp.write_text(json.dumps(v, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rp


def write_json(p: str | Path, obj: Any) -> Path:
    return write_atomic(p, canon_dump(obj) + "\n" if isinstance(obj, list) and len(obj) > 50 else obj)


def read_json(p: str | Path) -> Any:
    text, _ = decode_text(readable(p).read_bytes())
    return json.loads(text)


def read_records(p: str | Path) -> list[Any]:
    """Read records from either JSON (.json array/wrapped dict) or legacy line-delimited records."""
    path = readable(p)
    text, _ = decode_text(path.read_bytes())
    stripped = text.strip()
    if not stripped:
        return []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict) and isinstance(parsed.get("records"), list):
            return parsed["records"]
        return [parsed]
    except json.JSONDecodeError:
        return [json.loads(line) for line in stripped.splitlines() if line.strip()]


def write_json_records(p: str | Path, rows: Iterable[Any]) -> Path:
    """Persist structured records strictly as standard .json (never .jsonl)."""
    data = list(rows)
    return write_atomic(p, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return len(_TOKEN_RX.findall(text))


def truncate_text_bounded(
    text: str,
    max_chars: int = HARD_MAX_CHARS,
    marker: str = "\n...[TRUNCATED_AT_BOUNDED_LIMIT]",
) -> str:
    cap = max(64, min(HARD_MAX_CHARS, int(max_chars)))
    if len(text) <= cap and estimate_tokens(text) <= HARD_MAX_TOKENS:
        return text
    cut = max(0, cap - len(marker))
    out = text[:cut] + marker
    while estimate_tokens(out) > HARD_MAX_TOKENS and cut > 32:
        cut = int(cut * 0.85)
        out = text[:cut] + marker
    return out


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"off:{offset}".encode("ascii")).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> int | None:
    if not cursor:
        return None
    if cursor.isdigit():
        return int(cursor)
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
        if raw.startswith("off:") and raw[4:].isdigit():
            return int(raw[4:])
    except Exception:
        pass
    return None


def paginate_items(
    items: list[Any],
    *,
    offset: int = 0,
    limit: int = 20,
    max_chars: int = HARD_MAX_CHARS,
    cursor: str | None = None,
    search: str | None = None,
    regex: bool = False,
    cmd_prefix: str = "",
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Paginate arbitrary records/lines strictly under HARD_MAX_CHARS & 4096 tokens."""
    cur_off = decode_cursor(cursor)
    start = max(0, cur_off if cur_off is not None else int(offset))
    lim = max(1, min(MAX_PAGE_LIMIT, int(limit)))
    cap = max(256, min(HARD_MAX_CHARS, int(max_chars)))

    serialized: list[str] = []
    for item in items:
        s = item if isinstance(item, str) else canon_dump(item)
        if search:
            pat = search if regex else re.escape(search)
            if not re.search(pat, s, re.I):
                continue
        serialized.append(s)

    total = len(serialized)
    window = serialized[start : start + lim]

    footer_reserve = 360
    body_cap = max(128, cap - footer_reserve)
    per_row_max = max(120, body_cap // max(1, min(len(window), 8)))

    chosen: list[str] = []
    used_chars = 0
    for row in window:
        display = (
            row
            if len(row) <= per_row_max
            else row[: max(40, per_row_max - 28)] + "...(narrow --cols/--offset)"
        )
        add_len = len(display) + (1 if chosen else 0)
        if chosen and used_chars + add_len > body_cap:
            break
        if not chosen and len(display) > body_cap:
            display = display[: max(40, body_cap - 28)] + "...(narrow --cols/--offset)"
        chosen.append(display)
        used_chars += len(display) + (1 if len(chosen) > 1 else 0)

    shown = len(chosen)
    next_offset = start + shown if (start + shown) < total and shown > 0 else None
    next_cursor = encode_cursor(next_offset) if next_offset is not None else None
    next_cmd = ""
    if next_offset is not None and cmd_prefix:
        next_cmd = f"{cmd_prefix} --offset {next_offset} --limit {lim} --max-chars {cap}"

    meta: dict[str, Any] = {
        "offset": start,
        "shown": shown,
        "total": total,
        "truncated": next_offset is not None,
        "next_offset": next_offset,
        "next_cursor": next_cursor,
        "next_cmd": next_cmd,
    }
    if extra_meta:
        meta.update(extra_meta)

    footer = "---PAGE_META--- " + canon_dump(meta)
    if len(footer) > cap - 64:
        meta_slim = {k: meta[k] for k in ("offset", "shown", "total", "next_offset", "next_cmd") if k in meta}
        footer = "---PAGE_META--- " + canon_dump(meta_slim)
    body = "\n".join(chosen)
    rendered = f"{body}\n{footer}" if body else footer
    if len(rendered) > cap or estimate_tokens(rendered) > HARD_MAX_TOKENS:
        rendered = truncate_text_bounded(rendered, max_chars=cap)

    return {
        **meta,
        "items": chosen,
        "rendered": rendered,
        "char_count": len(rendered),
        "est_tokens": estimate_tokens(rendered),
    }


def md_escape(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def fmt_scalar(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        if abs(v) >= 1e4 or (0 < abs(v) < 1e-3):
            return f"{v:.3e}"
        return f"{v:.4g}"
    if isinstance(v, list):
        return "[" + ", ".join(fmt_scalar(x) for x in v[:8]) + (" ..." if len(v) > 8 else "") + "]"
    if isinstance(v, dict):
        return "; ".join(f"{k}={fmt_scalar(val)}" for k, val in sorted(v.items())[:8])
    return str(v)


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "_(no rows)_"
    head = "| " + " | ".join(md_escape(h) for h in headers) + " |"
    sep = "|" + "---|" * len(headers)
    body = ["| " + " | ".join(md_escape(fmt_scalar(c)) for c in row) + " |" for row in rows]
    return "\n".join([head, sep, *body])


def md_bullets(items: Iterable[str]) -> str:
    lines = [f"- {str(item).strip()}" for item in items if str(item).strip()]
    return "\n".join(lines) if lines else "- (none)"


def compile_final_reply_brief(
    *,
    status: str,
    deliverables: list[str],
    findings: list[str],
    warnings_or_gaps: list[str] | None = None,
    next_cmd: str = "",
    max_tokens: int = BRIEF_MAX_TOKENS,
    max_chars: int = BRIEF_MAX_CHARS,
) -> str:
    """Compile an informative <=400-token final_reply_brief.md (never pointer-only, zero dump())."""
    status_norm = "complete" if str(status).lower() in ("complete", "completed", "ok", "success") else "partial"
    deliv_str = ", ".join(deliverables[:8]) if deliverables else "result.json"
    header = f"# 分析简报 ({status_norm})\n\n交付文件：{deliv_str}。\n"

    gaps = [str(g).strip() for g in (warnings_or_gaps or []) if str(g).strip()]
    gap_lines = []
    if gaps:
        gap_lines.append("限制与缺口：" + "；".join(gaps[:3]) + "。")
    else:
        gap_lines.append("限制：仅反映输入样本与当前方法前提下之统计关联，非因果推断。")
    if status_norm != "complete" and next_cmd:
        gap_lines.append(f"恢复命令：`{next_cmd}`")
    footer = "\n" + "\n".join(gap_lines) + "\n"

    selected_findings: list[str] = []
    clean_findings = [str(f).strip() for f in findings if str(f).strip()]
    if not clean_findings:
        clean_findings = ["已完成输入结构化盘点与契约状态校验，详见主报告与结果文件。"]

    for idx, line in enumerate(clean_findings):
        trial = selected_findings + [f"- {line}"]
        candidate = header + "\n关键结论：\n" + "\n".join(trial) + footer
        if len(candidate) <= max_chars and estimate_tokens(candidate) <= max_tokens:
            selected_findings = trial
        elif idx == 0:
            budget = max(80, min(max_chars - len(header) - len(footer) - 24, 300))
            selected_findings = [f"- {line[:budget]}"]
            break
        else:
            break

    brief = header + "\n关键结论：\n" + "\n".join(selected_findings) + footer
    if len(brief) > max_chars or estimate_tokens(brief) > max_tokens:
        short_footer = f"\n限制：{gaps[0][:120] if gaps else '见uncertainty'}。\n"
        brief = header + "\n关键结论：\n" + selected_findings[0] + short_footer
        while (len(brief) > max_chars or estimate_tokens(brief) > max_tokens) and len(brief) > 80:
            brief = brief[:-20] + "\n"
    return brief
