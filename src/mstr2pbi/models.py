"""Domain models shared across the migrator (Pydantic v2).

Binding reference format (used in ``VisualSpec.bindings`` values), DAX-style quoting:
  * column:  ``'Table'[Column]``  e.g. ``'Orders'[Amount]``
  * measure: ``[Measure]``        e.g. ``[Total Sales]``
Escaping: in table names a single quote ``'`` is doubled (``''``); in column and
measure names a closing bracket ``]`` is doubled (``]]``). Everything else (spaces,
``[``, other quotes, non-ASCII) is literal. Tables are always quoted, so the forms
are unambiguous and ``parse_ref(col_ref(t, c)) == (t, c)``, ``parse_ref(measure_ref(m))
== (None, m)`` for any names. Always build refs with ``col_ref`` / ``measure_ref``;
validation compares against those strings (it never parses). Placeholder visuals
skip binding validation.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

Confidence = Literal["high", "medium", "low"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------- MSTR side ----------
class Box(_Model):
    """Position/size on a page, in source units."""
    x: float
    y: float
    width: float
    height: float


class FieldRef(_Model):
    mstr_id: str
    name: str
    kind: Literal["attribute", "metric", "derived_metric"]
    formula: str | None = None
    form: str | None = None


class Visual(_Model):
    key: str
    name: str
    mstr_type: str
    rows: list[FieldRef] = Field(default_factory=list)
    columns: list[FieldRef] = Field(default_factory=list)
    metrics: list[FieldRef] = Field(default_factory=list)
    position: Box | None = None
    raw: dict = Field(default_factory=dict)


class FilterDef(_Model):
    """A dossier/page filter: target field, operator and values (free-form)."""
    key: str
    name: str
    target: FieldRef | None = None
    operator: str | None = None
    values: list[str] = Field(default_factory=list)
    raw: dict = Field(default_factory=dict)


class PromptDef(_Model):
    """A dossier prompt."""
    key: str
    name: str
    kind: str | None = None
    default: str | None = None
    raw: dict = Field(default_factory=dict)


class DatasetRef(_Model):
    """Reference to a dataset/cube/report feeding the dossier."""
    id: str
    name: str
    kind: str | None = None


class Page(_Model):
    key: str
    name: str
    visuals: list[Visual] = Field(default_factory=list)
    filters: list[FilterDef] = Field(default_factory=list)


class Dossier(_Model):
    id: str
    name: str
    pages: list[Page] = Field(default_factory=list)
    datasets: list[DatasetRef] = Field(default_factory=list)
    filters: list[FilterDef] = Field(default_factory=list)
    prompts: list[PromptDef] = Field(default_factory=list)


# ---------- Mapping ----------
class ColumnRef(_Model):
    table: str
    column: str


class Mapping(_Model):
    mstr_id: str
    mstr_name: str
    snowflake: ColumnRef | None = None
    mysql: ColumnRef | None = None
    confidence: Confidence
    evidence: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _evidence_required(self):
        if self.mysql is not None and not self.evidence:
            if not (self.confidence == "low" and self.flags):
                raise ValueError(
                    "mapping with a MySQL target needs evidence "
                    "(or confidence='low' with at least one flag)"
                )
        return self


# ---------- Report spec ----------
class ColumnSpec(_Model):
    name: str
    data_type: str
    source_column: str


class TableSpec(_Model):
    name: str
    role: Literal["fact", "dimension", "flat"]
    columns: list[ColumnSpec] = Field(default_factory=list)


class RelationshipSpec(_Model):
    """from_table[from_column] -> to_table[to_column] (many-to-one by default)."""
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    cardinality: Literal["many_to_one", "one_to_one", "many_to_many"] = "many_to_one"


class MeasureSpec(_Model):
    name: str
    table: str
    dax: str
    source_mstr_id: str | None = None
    flagged: bool = False


class VisualSpec(_Model):
    key: str
    kind: str
    title: str
    bindings: dict[str, list[str]] = Field(default_factory=dict)
    position: Box
    placeholder: bool = False


class PageSpec(_Model):
    key: str
    name: str
    visuals: list[VisualSpec] = Field(default_factory=list)


def _esc_br(s: str) -> str:
    return s.replace("]", "]]")


def col_ref(table: str, column: str) -> str:
    return f"'{table.replace(chr(39), chr(39) * 2)}'[{_esc_br(column)}]"


def measure_ref(name: str) -> str:
    return f"[{_esc_br(name)}]"


def _read_bracket(s: str, i: int) -> tuple[str, int]:
    """Read ``[...]`` starting at s[i]=='['; return (unescaped, index after ']')."""
    out: list[str] = []
    i += 1
    while i < len(s):
        ch = s[i]
        if ch == "]":
            if s[i + 1 : i + 2] == "]":
                out.append("]")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    raise ValueError(f"unterminated bracket in reference: {s!r}")


def parse_ref(ref: str) -> tuple[str | None, str]:
    """Inverse of col_ref/measure_ref: (table, column) or (None, measure)."""
    if ref.startswith("["):
        name, end = _read_bracket(ref, 0)
        if end != len(ref):
            raise ValueError(f"invalid binding reference: {ref!r}")
        return None, name
    if ref.startswith("'"):
        i, out = 1, []
        while i < len(ref):
            if ref[i] == "'":
                if ref[i + 1 : i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                break
            out.append(ref[i])
            i += 1
        else:
            raise ValueError(f"invalid binding reference: {ref!r}")
        i += 1
        if ref[i : i + 1] != "[":
            raise ValueError(f"invalid binding reference: {ref!r}")
        col, end = _read_bracket(ref, i)
        if end != len(ref):
            raise ValueError(f"invalid binding reference: {ref!r}")
        return "".join(out), col
    raise ValueError(f"invalid binding reference: {ref!r}")


class ReportSpec(_Model):
    name: str
    mysql_host: str
    mysql_database: str
    tables: list[TableSpec] = Field(default_factory=list)
    relationships: list[RelationshipSpec] = Field(default_factory=list)
    measures: list[MeasureSpec] = Field(default_factory=list)
    pages: list[PageSpec] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_refs(self):
        cols = {t.name: {c.name for c in t.columns} for t in self.tables}
        for m in self.measures:
            if m.table not in cols:
                raise ValueError(f"measure {m.name!r} references unknown table {m.table!r}")
        for r in self.relationships:
            for t, c in ((r.from_table, r.from_column), (r.to_table, r.to_column)):
                if c not in cols.get(t, set()):
                    raise ValueError(f"relationship references unknown column {t}[{c}]")
        valid = {measure_ref(m.name) for m in self.measures}
        valid |= {col_ref(t.name, c.name) for t in self.tables for c in t.columns}
        for p in self.pages:
            for v in p.visuals:
                if v.placeholder:
                    continue
                for role, refs in v.bindings.items():
                    for ref in refs:
                        if ref not in valid:
                            raise ValueError(
                                f"visual {v.key!r} binding {role!r}: undeclared reference {ref!r}"
                            )
        return self


# ---------- JSON helpers ----------
M = TypeVar("M", bound=BaseModel)


def write_json(model: BaseModel, path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(model.model_dump_json(indent=2), encoding="utf-8", newline="\n")


def read_json(cls: type[M], path: str | Path) -> M:
    return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
