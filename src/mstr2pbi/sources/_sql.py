"""Shared helpers for the read-only SQL metadata sources."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Only NUL and control characters are refused; every other character (spaces, quotes,
# dots, ';', non-ASCII, ...) is legal and made inert by quoting with the quote doubled.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_QUOTED_RE = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`(?:[^`]|``)*`")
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


Name = "str | tuple[str, ...]"  # a single identifier, or (schema, table) parts


def check_part(name: str) -> str:
    if not isinstance(name, str) or not name or len(name) > 255 or _CONTROL_RE.search(name):
        raise UnsafeIdentifierError("identifier is empty, too long or has control characters")
    return name


def parts_of(name: "str | tuple[str, ...] | list[str]") -> tuple[str, ...]:
    """A plain str is ONE identifier (a literal '.' is part of the name); qualified names
    are passed as separate parts, e.g. ``("schema", "table")``."""
    parts = (name,) if isinstance(name, str) else tuple(name)
    if not 1 <= len(parts) <= 3:
        raise UnsafeIdentifierError("qualified name must have 1-3 parts")
    return tuple(check_part(p) for p in parts)


def quote_identifier(name: "str | tuple[str, ...]", quote: str) -> str:
    """Quote each part (quote char doubled); parts are joined with '.'."""
    return ".".join(f"{quote}{p.replace(quote, quote * 2)}{quote}" for p in parts_of(name))


def assert_readonly(sql: str) -> str:
    if not _READONLY_RE.match(sql) or ";" in _QUOTED_RE.sub("", sql):
        raise SourceError("refusing to run a non read-only or multi-statement query")
    return sql


def cap_limit(limit: int, sample_rows: int) -> int:
    """Rows to fetch: 0 when sampling is disabled, else min(limit, sample_rows)."""
    if sample_rows <= 0 or limit <= 0:
        return 0
    return min(int(limit), int(sample_rows))


def null_rate(total: int | None, non_null: int | None) -> float:
    return 0.0 if not total else (total - (non_null or 0)) / total
