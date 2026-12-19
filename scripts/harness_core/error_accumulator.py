"""Structured ErrorAccumulator: collect all validation/audit errors before exiting 2."""

from __future__ import annotations

import json
from typing import Any


class AccumulatedValidationError(Exception):
    """Raised when an ErrorAccumulator contains one or more blocking errors."""

    def __init__(self, accumulator: "ErrorAccumulator", message: str = ""):
        self.accumulator = accumulator
        if not message:
            issues = accumulator.blocking_issues(limit=5)
            message = f"{accumulator.error_count} blocking error(s): " + "; ".join(issues)
        super().__init__(message)


class ErrorAccumulator:
    """Accumulate all errors and warnings in a single pass with actionable fix hints."""

    def __init__(self, stage: str = "validation"):
        self.stage = stage
        self._errors: list[dict[str, Any]] = []
        self._warnings: list[dict[str, Any]] = []
        self._seen: set[tuple[str, str, str, str]] = set()

    def add(
        self,
        code: str,
        message: str,
        path: str = "$",
        fix_hint: str = "",
        severity: str = "error",
        meta: dict[str, Any] | None = None,
    ) -> None:
        sev = "warning" if severity == "warning" else "error"
        key = (sev, str(code), str(path), str(message))
        if key in self._seen:
            return
        self._seen.add(key)
        item: dict[str, Any] = {
            "code": str(code),
            "path": str(path),
            "message": str(message),
            "fix_hint": str(fix_hint).strip(),
            "severity": sev,
        }
        if meta:
            item["meta"] = meta
        if sev == "warning":
            self._warnings.append(item)
        else:
            self._errors.append(item)

    def add_warning(
        self,
        code: str,
        message: str,
        path: str = "$",
        fix_hint: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        self.add(code, message, path=path, fix_hint=fix_hint, severity="warning", meta=meta)

    def check(
        self,
        condition: bool,
        code: str,
        message: str,
        path: str = "$",
        fix_hint: str = "",
        severity: str = "error",
        meta: dict[str, Any] | None = None,
    ) -> bool:
        if not condition:
            self.add(code, message, path=path, fix_hint=fix_hint, severity=severity, meta=meta)
            return False
        return True

    def merge(self, other: "ErrorAccumulator") -> None:
        for item in other._errors + other._warnings:
            self.add(
                item["code"],
                item["message"],
                path=item["path"],
                fix_hint=item.get("fix_hint", ""),
                severity=item.get("severity", "error"),
                meta=item.get("meta"),
            )

    def extend_from_schema_errors(self, schema_errors: list[Any], prefix_code: str = "SCHEMA_VIOLATION") -> None:
        for err in schema_errors:
            if isinstance(err, dict):
                self.add(
                    err.get("code", prefix_code),
                    err.get("message", "schema validation failed"),
                    path=err.get("path", "$"),
                    fix_hint=err.get("fix_hint", "Check output_contract/schema constraints and re-project."),
                )
            else:
                text = str(err)
                path = text.split(" ", 1)[0] if " " in text else "$"
                self.add(
                    prefix_code,
                    text,
                    path=path,
                    fix_hint="Inspect skeleton_hints.json or schema definition and fix all flagged fields.",
                )

    @property
    def error_count(self) -> int:
        return len(self._errors)

    @property
    def warning_count(self) -> int:
        return len(self._warnings)

    @property
    def has_errors(self) -> bool:
        return bool(self._errors)

    @property
    def errors(self) -> list[dict[str, Any]]:
        return list(self._errors)

    @property
    def warnings(self) -> list[dict[str, Any]]:
        return list(self._warnings)

    def blocking_issues(self, limit: int | None = None) -> list[str]:
        items = self._errors if limit is None else self._errors[:limit]
        return [f"[{e['code']}] {e['path']}: {e['message']}" for e in items]

    def advisory_issues(self, limit: int | None = None) -> list[str]:
        items = self._warnings if limit is None else self._warnings[:limit]
        return [f"[{w['code']}] {w['path']}: {w['message']}" for w in items]

    def fix_hints(self, limit: int = 20) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for e in self._errors:
            hint = e.get("fix_hint", "").strip()
            if hint and hint not in seen:
                seen.add(hint)
                out.append(hint)
                if len(out) >= limit:
                    break
        return out

    def to_dict(self, max_errors: int = 50) -> dict[str, Any]:
        shown = self._errors[:max_errors]
        return {
            "stage": self.stage,
            "ok": not self._errors,
            "error_count": len(self._errors),
            "warning_count": len(self._warnings),
            "truncated_errors": max(0, len(self._errors) - len(shown)),
            "blocking_issues": self.blocking_issues(limit=max_errors),
            "error_details": shown,
            "fix_hints": self.fix_hints(limit=20),
            "advisory_issues": self.advisory_issues(limit=20),
        }

    def to_bounded_text(self, max_chars: int = 3200) -> str:
        payload = self.to_dict(max_errors=50)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if len(text) <= max_chars:
            return text
        for cap in (20, 10, 5, 3, 1):
            payload = self.to_dict(max_errors=cap)
            payload["error_details"] = [
                {
                    "code": e["code"],
                    "path": e["path"],
                    "message": e["message"][:160],
                    "fix_hint": e["fix_hint"][:160],
                }
                for e in payload["error_details"]
            ]
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if len(text) <= max_chars:
                return text
        return text[: max(0, max_chars - 32)] + '..."}'

    def raise_if_errors(self) -> None:
        if self._errors:
            raise AccumulatedValidationError(self)

    def exit_code(self) -> int:
        return 2 if self._errors else 0
