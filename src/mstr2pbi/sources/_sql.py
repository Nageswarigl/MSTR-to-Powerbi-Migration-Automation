"""Shared helpers for the read-only SQL metadata sources."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Letters, digits, underscore, dollar, space, hyphen. Anything else (quotes, backticks,
# semicolons, comments, control characters, ...) is rejected outright.
_IDENT_RE = re.compile(r"^[^\W\d][\w$ \-]*$|^\d[\w$ \-]*$", re.UNICODE)
_READONLY_RE = re.compile(r"^\s*(SELECT|DESCRIBE|DESC|SHOW)\b", re.IGNORECASE)


class SourceError(RuntimeError):
    """Metadata-source failure. Messages never contain credentials."""


class UnsafeIdentifierError(SourceError, ValueError):
    pass


@dataclass(frozen=True)
class ObjectInfo:
    name: str
    kind: str  # "table" | "view"


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    data_type: str
    nullable: bool


@dataclass(frozen=True)
class ColumnProfile:
    """Aggregates only. All None when profiling is disabled."""
    distinct: int | None
    min: Any
    max: Any
    null_rate: float | None


def split_identifier(name: str, max_parts: int = 3) -> list[str]:
    """Validate a (possibly dotted) identifier and return its parts."""
    if not isinstance(name, str) or not name:
        raise UnsafeIdentifierError("identifier must be a non-empty string")
    parts = name.split(".")
    if len(parts) > max_parts:
        raise UnsafeIdentifierError("identifier has too many dotted parts")
    for p in parts:
        if len(p) > 255 or not _IDENT_RE.match(p) or p != p.strip():
            raise UnsafeIdentifierError("identifier contains disallowed characters")
    return parts


def quote_identifier(name: str, quote: str, max_parts: int = 3) -> str:
    """Validate then quote (quote char doubled defensively) each dotted part."""
    return ".".join(f"{quote}{p.replace(quote, quote * 2)}{quote}"
                    for p in split_identifier(name, max_parts))


def assert_readonly(sql: str) -> str:
    if not _READONLY_RE.match(sql):
        raise SourceError("refusing to run a non read-only statement")
    return sql


def cap_limit(limit: int, sample_rows: int) -> int:
    """Rows to fetch: 0 when sampling is disabled, else min(limit, sample_rows)."""
    if sample_rows <= 0 or limit <= 0:
        return 0
    return min(int(limit), int(sample_rows))


def null_rate(total: int | None, non_null: int | None) -> float:
    return 0.0 if not total else (total - (non_null or 0)) / total
