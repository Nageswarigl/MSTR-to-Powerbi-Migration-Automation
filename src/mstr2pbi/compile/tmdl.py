"""Compile a ReportSpec into a PBIP semantic model in TMDL format (Import mode, MySQL).

Output (``out_dir`` is the ``<Name>.SemanticModel`` folder)::

    definition.pbism                  {"version": "4.2"} -> TMDL definition folder
    definition/database.tmdl          database / compatibilityLevel: 1567
    definition/model.tmdl             model Model + ``ref table`` per table (spec order)
    definition/relationships.tmdl     only when the spec declares relationships
    definition/tables/<file>.tmdl     one per table; file name sanitised, object name real

Syntax sources (checked 2026-12-01):
  * TMDL overview - https://learn.microsoft.com/en-us/analysis-services/tmdl/tmdl-overview
    - names are single-quoted when they contain ``. = : '`` or whitespace; ``'`` is doubled.
      We quote more conservatively: any char that is not a Unicode letter/digit/underscore,
      or a leading digit (a quoted name is always valid). Non-ASCII letters stay unquoted.
    - TAB indentation; level 1 object, level 2 properties, level 3 multi-line expressions.
    - multi-line expressions start on the line after ``=`` and are indented one level deeper
      than the object's properties; empty lines are kept, whitespace-only lines and trailing
      whitespace are not round-trip safe -> those expressions use the ```` ``` ```` fence form,
      whose closing delimiter sets the left boundary.
    - ``/// text`` above an object is its Description; ``annotation Name = value``.
    - text property values: optional surrounding ``"``; required when leading/trailing
      whitespace; inside quotes ``"`` is doubled.
    - fully qualified column references use dot notation: ``'Table 1'.'Column 1'``.
    - ``ref table X`` in model.tmdl fixes table order.
  * PBIP semantic model folder -
    https://learn.microsoft.com/en-us/power-bi/developer/projects/projects-dataset
    (definition.pbism version >= 4.0 allows the TMDL ``definition`` folder; schema
    https://developer.microsoft.com/json-schemas/fabric/item/semanticModel/definitionProperties/1.0.0/schema.json
    requires ``$schema`` and ``version``; ``settings`` optional).
  * MySQL.Database - https://learn.microsoft.com/en-us/powerquery-m/mysql-database
    (``ReturnSingleDatabase=true`` -> only the given database's tables). The navigation step
    ``Source{[Schema="<db>",Item="<table>"]}[Data]`` is the form Power BI Desktop generates
    for MySQL (MySQL schema == database); confirmed via community threads, not an MS doc.
  * MySQL connector (needs Oracle MySQL Connector/NET in Desktop) -
    https://learn.microsoft.com/en-us/power-query/connectors/mysql-database
  * M text literals: ``"`` doubled; ``#(`` starts an escape so a literal ``#(`` is written
    ``#(#)(``; control characters as ``#(cr)``/``#(lf)``/``#(tab)``/``#(XXXX)``.

Data type mapping (ColumnSpec.data_type -> TMDL ``dataType``), matched on the lower-cased
base type name (``decimal(10,2) unsigned`` -> ``decimal``):

  ======================================================  ==========  ==========================
  source type                                             dataType    note
  ======================================================  ==========  ==========================
  tinyint(1), bool, boolean, bit(1)                       boolean     Connector/NET tinyint(1)
  tinyint, smallint, mediumint, int, integer, bigint,     int64       unsigned bigint may overflow
  year, int64, long
  decimal, numeric, float, double, real, number           double      Desktop's "Decimal number"
  currency, fixed_decimal, money                          decimal     Fixed decimal (4 digits)
  date, datetime, timestamp, time, datetime2              dateTime
  char, varchar, text family, enum, set, json, string     string
  binary, varbinary, blob family, bit(n>1), geometry...   string      fallback: /// comment + M
  anything unrecognised                                   string        converts value to text
  ======================================================  ==========  ==========================

summarizeBy: ``sum`` for int64/double/decimal columns that are not a relationship key,
``none`` otherwise. lineageTag is omitted (optional; Desktop adds it on save).

Secrets rule: only modelled structural fields are written (names, types, source columns,
DAX, host, database). ``ReportSpec.flags``, ``MeasureSpec.source_mstr_id`` and any other
notes are never emitted; a flagged measure gets only the fixed NEEDS REVIEW description and
annotation. A host containing ``@``/``;``/``=``/whitespace is rejected (embedded credentials or
connection-string fragments). Recompiling removes ``<out_dir>/definition`` first so stale table
files never load. Files are UTF-8 without BOM, LF line endings.
"""
from __future__ import annotations

import json
import re
import shutil
import textwrap
import unicodedata
import uuid
from pathlib import Path

from mstr2pbi.models import MeasureSpec, RelationshipSpec, ReportSpec, TableSpec

COMPATIBILITY_LEVEL = 1567
PBISM_VERSION = "4.2"
PBISM_SCHEMA = ("https://developer.microsoft.com/json-schemas/fabric/item/semanticModel/"
                "definitionProperties/1.0.0/schema.json")
NEEDS_REVIEW = ("NEEDS REVIEW: this measure was flagged during migration; "
                "verify the DAX before use.")
_REL_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "mstr2pbi:relationship")

# ---------------------------------------------------------------- names / literals
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def quote_tmdl_name(name: str) -> str:
    """TMDL object name: bare if only letters/digits/_ (not leading digit), else '...'."""
    if not name or _CONTROL.search(name):
        raise ValueError(f"TMDL object name cannot be empty or contain control characters: {name!r}")
    if all(ch.isalnum() or ch == "_" for ch in name) and not name[0].isdigit():
        return name
    return "'" + name.replace("'", "''") + "'"


def _column_path(table: str, column: str) -> str:
    return f"{quote_tmdl_name(table)}.{quote_tmdl_name(column)}"


def _text_value(value: str) -> str:
    """TMDL single-line text property value."""
    if not value or _CONTROL.search(value):
        raise ValueError(f"TMDL property value cannot be empty or contain control characters: {value!r}")
    if value != value.strip() or '"' in value:
        return '"' + value.replace('"', '""') + '"'
    return value


_M_ESCAPES = {"\r": "#(cr)", "\n": "#(lf)", "\t": "#(tab)"}


def m_string(value: str) -> str:
    """Power Query M text literal."""
    out = []
    for i, ch in enumerate(value):
        if ch == '"':
            out.append('""')
        elif ch == "#" and value[i + 1 : i + 2] == "(":
            out.append("#(#)")
        elif ch in _M_ESCAPES:
            out.append(_M_ESCAPES[ch])
        elif _CONTROL.match(ch):
            out.append(f"#({ord(ch):04X})")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


# ---------------------------------------------------------------- file names
_ILLEGAL_FS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}
_MAX_STEM = 100


def safe_file_stem(name: str, used: set[str]) -> str:
    """Filesystem-safe (Windows/macOS/Linux) unique stem; ``used`` holds casefolded NFC keys."""
    stem = _ILLEGAL_FS.sub("_", unicodedata.normalize("NFC", name)).strip(" .")[:_MAX_STEM]
    stem = stem.rstrip(" .") or "_"
    if stem.split(".")[0].lower() in _RESERVED:
        stem = "_" + stem
    candidate, n = stem, 1
    while candidate.casefold() in used:
        n += 1
        candidate = f"{stem}_{n}"
    used.add(candidate.casefold())
    return candidate


# ---------------------------------------------------------------- data types
_BOOL = {"bool", "boolean"}
_INT = {"tinyint", "smallint", "mediumint", "int", "integer", "bigint", "year", "int64", "long"}
_DOUBLE = {"decimal", "numeric", "dec", "float", "double", "real", "number"}
_FIXED = {"currency", "fixed_decimal", "money"}
_DATE = {"date", "datetime", "timestamp", "time", "datetime2"}
_TEXT = {"char", "varchar", "tinytext", "text", "mediumtext", "longtext", "enum", "set", "json",
         "string", "nchar", "nvarchar"}


def _type_parts(data_type: str) -> tuple[str, str]:
    t = data_type.strip().lower()
    m = re.match(r"([a-z_0-9 ]+?)\s*(\(([^)]*)\))?(\s+(unsigned|signed|zerofill).*)?$", t)
    if not m:
        return t, ""
    base = m.group(1).replace("double precision", "double").strip()
    return base, (m.group(3) or "").strip()


def _map_type(data_type: str) -> tuple[str, bool]:
    """(TMDL dataType, is_fallback)."""
    base, arg = _type_parts(data_type)
    if base in _BOOL or (base == "tinyint" and arg == "1") or (base == "bit" and arg in ("", "1")):
        return "boolean", False
    if base in _INT:
        return "int64", False
    if base in _DOUBLE:
        return "double", False
    if base in _FIXED:
        return "decimal", False
    if base in _DATE:
        return "dateTime", False
    if base in _TEXT:
        return "string", False
    return "string", True


def tmdl_data_type(data_type: str) -> str:
    return _map_type(data_type)[0]


# ---------------------------------------------------------------- expressions
def _expression(prefix: str, expr: str, level: int) -> list[str]:
    """``prefix = expr`` as one line, indented block, or ``` fence (``level`` = block tabs)."""
    text = expr.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ValueError(f"empty expression for {prefix.strip()!r}")
    if "```" in text:
        raise ValueError(f"expression for {prefix.strip()!r} contains ``` which TMDL cannot represent")
    lines = textwrap.dedent(text).split("\n")
    if len(lines) == 1:
        return [f"{prefix} = {lines[0]}"]
    ind = "\t" * level
    body = [ind + ln if ln.strip() else "" for ln in lines]
    needs_fence = any(ln != ln.rstrip() for ln in lines) or any(ln and not ln.strip() for ln in lines)
    if needs_fence:
        return [f"{prefix} = ```", *body, ind + "```"]
    return [f"{prefix} =", *body]


def _m_source(spec: ReportSpec, table: TableSpec, fallback_cols: list[str]) -> str:
    sources = list(dict.fromkeys(c.source_column for c in table.columns))
    lines = [
        "let",
        f"    Source = MySQL.Database({m_string(spec.mysql_host)}, "
        f"{m_string(spec.mysql_database)}, [ReturnSingleDatabase=true]),",
        f"    Data = Source{{[Schema={m_string(spec.mysql_database)},Item={m_string(table.name)}]}}[Data],",
        "    Selected = Table.SelectColumns(Data, {" + ", ".join(m_string(s) for s in sources) + "})",
    ]
    last = "Selected"
    if fallback_cols:
        conv = "each if _ is binary then Binary.ToText(_, BinaryEncoding.Base64) else Text.From(_), type text"
        pairs = ", ".join("{" + m_string(c) + ", " + conv + "}" for c in dict.fromkeys(fallback_cols))
        lines[-1] += ","
        lines.append("    AsText = Table.TransformColumns(Selected, {" + pairs + "})")
        last = "AsText"
    lines += ["in", f"    {last}"]
    return "\n".join(lines)


# ---------------------------------------------------------------- validation
def _check(spec: ReportSpec) -> None:
    if not spec.mysql_host or re.search(r"[@;=\s]", spec.mysql_host):
        raise ValueError("mysql_host must be a bare host[:port] (no credentials or connection-string parts)")
    if not spec.mysql_database or _CONTROL.search(spec.mysql_database):
        raise ValueError("mysql_database must be a non-empty plain name")
    seen: set[str] = set()
    for t in spec.tables:
        if t.name.casefold() in seen:
            raise ValueError(f"duplicate table name {t.name!r} (names are case-insensitive)")
        seen.add(t.name.casefold())
        if not t.columns:
            raise ValueError(f"table {t.name!r} has no columns")
        cols: set[str] = set()
        for c in t.columns:
            if c.name.casefold() in cols:
                raise ValueError(f"duplicate column {t.name!r}[{c.name!r}]")
            cols.add(c.name.casefold())
        for m in spec.measures:
            if m.table == t.name and m.name.casefold() in cols:
                raise ValueError(f"measure {m.name!r} clashes with a column of table {t.name!r}")
    names: set[str] = set()
    for m in spec.measures:
        if m.name.casefold() in names:
            raise ValueError(f"duplicate measure name {m.name!r}")
        names.add(m.name.casefold())


# ---------------------------------------------------------------- rendering
def _render_measure(m: MeasureSpec) -> list[str]:
    out = [f"\t/// {NEEDS_REVIEW}"] if m.flagged else []
    out += _expression(f"\tmeasure {quote_tmdl_name(m.name)}", m.dax, 3)
    if m.flagged:
        out.append("\t\tannotation MSTR2PBI_NeedsReview = true")
    return out


def _render_table(spec: ReportSpec, table: TableSpec, keys: set[tuple[str, str]]) -> str:
    blocks: list[list[str]] = []
    for m in spec.measures:
        if m.table == table.name:
            blocks.append(_render_measure(m))
    fallback: list[str] = []
    for c in table.columns:
        dtype, is_fallback = _map_type(c.data_type)
        block = []
        if is_fallback:
            fallback.append(c.source_column)
            shown = _CONTROL.sub(" ", c.data_type).strip()
            block.append(f"\t/// Source type {shown} not supported; loaded as string")
        numeric = dtype in ("int64", "double", "decimal") and (table.name, c.name) not in keys
        block += [
            f"\tcolumn {quote_tmdl_name(c.name)}",
            f"\t\tdataType: {dtype}",
            f"\t\tsummarizeBy: {'sum' if numeric else 'none'}",
            f"\t\tsourceColumn: {_text_value(c.source_column)}",
        ]
        blocks.append(block)
    part = [f"\tpartition {quote_tmdl_name(table.name)} = m", "\t\tmode: import"]
    part += _expression("\t\tsource", _m_source(spec, table, fallback), 4)
    blocks.append(part)
    lines = [f"table {quote_tmdl_name(table.name)}", ""]
    for b in blocks:
        lines += b + [""]
    return "\n".join(lines)


def _relationship_id(r: RelationshipSpec) -> str:
    key = json.dumps([r.from_table, r.from_column, r.to_table, r.to_column], ensure_ascii=False)
    return str(uuid.uuid5(_REL_NAMESPACE, key))


def _render_relationships(rels: list[RelationshipSpec]) -> str:
    blocks = []
    for r in rels:
        b = [f"relationship {_relationship_id(r)}"]
        if r.cardinality == "one_to_one":
            b.append("\tfromCardinality: one")
        elif r.cardinality == "many_to_many":
            b.append("\ttoCardinality: many")
        b += [f"\tfromColumn: {_column_path(r.from_table, r.from_column)}",
              f"\ttoColumn: {_column_path(r.to_table, r.to_column)}"]
        blocks.append("\n".join(b) + "\n")
    return "\n".join(blocks)


def _render_model(spec: ReportSpec) -> str:
    lines = ["model Model", "\tculture: en-US", "\tdefaultPowerBIDataSourceVersion: powerBI_V3",
             "\tsourceQueryCulture: en-US", "\tdataAccessOptions", "\t\tlegacyRedirects",
             "\t\treturnErrorValuesAsNull", ""]
    lines += [f"ref table {quote_tmdl_name(t.name)}" for t in spec.tables]
    return "\n".join(lines) + "\n"


def _write(path: Path, text: str, written: list[Path]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    written.append(path)


def compile_semantic_model(spec: ReportSpec, out_dir: Path) -> list[Path]:
    """Write the TMDL semantic model for ``spec`` under ``out_dir``; return written paths."""
    _check(spec)
    out_dir = Path(out_dir)
    definition = out_dir / "definition"
    if definition.exists():
        shutil.rmtree(definition)
    written: list[Path] = []
    pbism = {"$schema": PBISM_SCHEMA, "version": PBISM_VERSION, "settings": {}}
    _write(out_dir / "definition.pbism", json.dumps(pbism, indent=2) + "\n", written)
    _write(definition / "database.tmdl",
           f"database\n\tcompatibilityLevel: {COMPATIBILITY_LEVEL}\n", written)
    _write(definition / "model.tmdl", _render_model(spec), written)
    if spec.relationships:
        _write(definition / "relationships.tmdl", _render_relationships(spec.relationships), written)
    keys = {(r.from_table, r.from_column) for r in spec.relationships}
    keys |= {(r.to_table, r.to_column) for r in spec.relationships}
    used: set[str] = set()
    for t in spec.tables:
        stem = safe_file_stem(t.name, used)
        _write(definition / "tables" / f"{stem}.tmdl", _render_table(spec, t, keys), written)
    return written
