"""Deterministic, read-only tools for the migration agent.

Design rules (see the Task 10 report for details):

* Every tool returns a short ``str``. Failures come back as ``"ERROR (<tool>): ..."``
  strings the agent can act on; never tracebacks.
* Every string a tool returns or writes passes through :func:`redact`, which removes
  the configured secret values (passwords, private key, passphrase, LLM secret).
* Results larger than :data:`INLINE_LIMIT` characters are written to
  ``<run_dir>/sources/<name>.json`` and the tool returns the *virtual* path
  (``/sources/...``, as seen by the agent's ``read_file``) plus a short summary.
* Paths given to tools are virtual paths inside the run directory; ``..``, ``~`` and
  anything resolving outside the run directory is refused.
* Deterministic code writes the canonical artifacts: ``01_dossier.json`` (normalised
  dossier), ``02_schemas.json`` (every schema fact a tool fetched), ``03_mapping.json``
  (validated draft + overrides + existence check) and ``04_spec.json`` (validated
  spec, refs built with ``models.col_ref``/``measure_ref``). The agent writes only
  drafts (``03_mapping.draft.json``, ``04_spec.draft.json``) and ``report_notes.md``.

Binding references in a spec draft are written as objects, never hand-escaped::

    {"table": "Sales 'EU'", "column": "Amount"}   -> col_ref("Sales 'EU'", "Amount")
    {"measure": "Total Sales"}                     -> measure_ref("Total Sales")

A string is accepted only if it is already a canonical ref (``parse_ref`` round-trips);
the spec validator then requires it to equal a declared column/measure ref exactly.
"""
from __future__ import annotations

import hashlib
import json
import re
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, SecretStr, ValidationError

from mstr2pbi.agent.fsguard import BUILD_PREFIX
from mstr2pbi.compile.pbip import compile_pbip
from mstr2pbi.compile.pbir import report_notes
from mstr2pbi.config import Settings
from mstr2pbi.models import (
    Mapping, ReportSpec, col_ref, measure_ref, parse_ref,
)
from mstr2pbi.overrides import OverrideEntry, apply_overrides, load_overrides, save_override
from mstr2pbi.sources.mstr import normalize_dossier
from mstr2pbi.validate import format_issues, validate_pbip

INLINE_LIMIT = 4000          # characters returned inline; larger results go to a file
MAX_COMPILE_ATTEMPTS = 5     # bounded compile/fix loop
MAX_PROFILE_COLUMNS = 40
MAX_ERROR_CHARS = 300
SOURCES_DIR = "sources"
PBIP_DIR = "pbip"

DOSSIER_FILE = "01_dossier.json"
SCHEMAS_FILE = "02_schemas.json"
MAPPING_FILE = "03_mapping.json"
MAPPING_DRAFT = "03_mapping.draft.json"
SPEC_FILE = "04_spec.json"
SPEC_DRAFT = "04_spec.draft.json"
NOTES_FILE = "report_notes.md"
VALIDATION_JSON = "validation.json"
VALIDATION_TXT = "validation.txt"

INTERACTIVE_TOOLS = ("ask_user", "confirm_mapping")
COMPILE_DOC = (
    'Validate the spec draft (bindings as {"table","column"} / {"measure"} objects; '
    'optional "include": [paths] of parts with tables/relationships/measures/pages/flags '
    'lists), check every table/column exists in MySQL, write the canonical /04_spec.json, '
    'compile the PBIP into /pbip/ and validate it. Returns a short error list or the '
    'validation summary. A failed compile changes nothing on disk. Limited attempts per '
    'run (only attempts that reach the compiler count).')
_SPEC_LIST_KEYS = ("tables", "relationships", "measures", "pages", "flags")


# ---------------------------------------------------------------- context
@dataclass
class RunContext:
    """Everything a tool needs for one run. Sources are duck-typed (fakes in tests)."""

    settings: Settings
    run_dir: Path
    mstr: Any
    snowflake: Any
    mysql: Any
    overrides_path: Path | None = None
    compile_attempts: int = field(default=0, init=False)
    schemas: dict = field(default_factory=dict, init=False)
    _mysql_columns: dict = field(default_factory=dict, init=False, repr=False)
    _mysql_tables: list | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.run_dir = Path(self.run_dir).resolve()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        if self.overrides_path is not None:
            self.overrides_path = Path(self.overrides_path)


class ToolError(Exception):
    """A failure whose message is safe and useful to show to the agent."""


# ---------------------------------------------------------------- secrets
def secret_values(settings: Settings) -> list[str]:
    """Every configured secret, plus each long line of multi-line secrets (PEM bodies)."""
    found: list[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, SecretStr):
            v = obj.get_secret_value()
            if v:
                found.append(v)
                found.append(json.dumps(v, ensure_ascii=False)[1:-1])  # as escaped in JSON
                found.extend(line.strip() for line in v.splitlines()
                             if len(line.strip()) >= 8 and "-----" not in line)
        elif isinstance(obj, BaseModel):
            for name in type(obj).model_fields:
                walk(getattr(obj, name))

    walk(settings)
    return sorted({s for s in found if len(s) >= 4}, key=len, reverse=True)


def redact(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s in text:
            text = text.replace(s, "***")
    return text


def _short(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


# ---------------------------------------------------------------- paths & files
def resolve_run_path(ctx: RunContext, vpath: str) -> Path:
    """Map an agent-visible path (``/x/y.json`` or ``x/y.json``) into the run dir."""
    if not isinstance(vpath, str) or not vpath.strip():
        raise ToolError("path is empty")
    p = vpath.strip().replace("\\", "/")
    if p.startswith("~") or ".." in p.split("/"):
        raise ToolError("path must stay inside the run directory (no '..' or '~')")
    real = (ctx.run_dir / p.lstrip("/")).resolve()
    if real != ctx.run_dir and ctx.run_dir not in real.parents:
        raise ToolError("path must stay inside the run directory")
    return real


def _vpath(ctx: RunContext, real: Path) -> str:
    return "/" + real.relative_to(ctx.run_dir).as_posix()


def _to_jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, bytes):
        return f"<{len(obj)} bytes>"
    return str(obj)


def _dumps(obj: Any, indent: int | None = 2) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=indent, default=_to_jsonable)


def _write_text(ctx: RunContext, rel: str, text: str) -> str:
    real = resolve_run_path(ctx, rel)
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text(redact(text, secret_values(ctx.settings)), encoding="utf-8", newline="\n")
    return _vpath(ctx, real)


def _slug(*parts: Any) -> str:
    raw = "_".join(str(p) for p in parts if p not in (None, ""))
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._")[:60] or "result"
    return f"{base}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]}"


def _emit(ctx: RunContext, name: str, payload: Any, summary: str) -> str:
    """Return payload inline when small, else save it under /sources/ and return the path."""
    is_text = isinstance(payload, str)
    text = payload if is_text else _dumps(payload)
    inline = f"{summary}\n{text}"
    if len(inline) <= INLINE_LIMIT:
        return inline
    path = _write_text(ctx, f"{SOURCES_DIR}/{name}.{'txt' if is_text else 'json'}", text)
    return (f"{summary}\nFull result ({len(text)} chars) saved to {path} ; "
            f"read it with read_file (use offset/limit for large files).")


# ---------------------------------------------------------------- schema cache (02)
def _record(ctx: RunContext, section: str, key: str, field_name: str, value: Any) -> None:
    sec = ctx.schemas.setdefault(section, {})
    if section == "mysql":
        sec.setdefault("database", ctx.settings.mysql.database)
    if key:
        sec.setdefault(field_name, {})[key] = value
    else:
        sec[field_name] = value
    _write_text(ctx, SCHEMAS_FILE, _dumps(ctx.schemas))


def _mysql_tables(ctx: RunContext) -> list[str]:
    if ctx._mysql_tables is None:
        ctx._mysql_tables = [str(t) for t in ctx.mysql.list_tables()]
    return ctx._mysql_tables


def _mysql_columns(ctx: RunContext, table: str) -> list[dict]:
    if table not in ctx._mysql_columns:
        cols = [_to_jsonable(c) for c in ctx.mysql.describe(table)]
        ctx._mysql_columns[table] = cols
        _record(ctx, "mysql", table, "columns", cols)
    return ctx._mysql_columns[table]


def check_mysql_targets(ctx: RunContext, pairs: list[tuple[str, str]]) -> list[str]:
    """Return problems for (table, column) pairs missing from the MySQL datamart.

    Raises the source's exception when MySQL cannot be reached (callers decide)."""
    problems: list[str] = []
    tables = set(_mysql_tables(ctx))
    for table, column in pairs:
        if table not in tables:
            problems.append(f"table {table!r} not found in MySQL database "
                            f"{ctx.settings.mysql.database!r}")
            continue
        names = {c["name"] for c in _mysql_columns(ctx, table)}
        if column not in names:
            problems.append(f"column {column!r} not found in MySQL table {table!r}")
    return list(dict.fromkeys(problems))


# ---------------------------------------------------------------- refs & spec drafts
def binding_ref(item: Any) -> str:
    """Convert one draft binding into a canonical ref (see module docstring)."""
    if isinstance(item, dict):
        keys = set(item)
        if keys == {"table", "column"} and all(isinstance(item[k], str) for k in keys):
            return col_ref(item["table"], item["column"])
        if keys == {"measure"} and isinstance(item["measure"], str):
            return measure_ref(item["measure"])
        raise ValueError(f"binding object must be {{table, column}} or {{measure}}, "
                         f"got keys {sorted(keys)}")
    if isinstance(item, str):
        try:
            table, name = parse_ref(item)
        except ValueError:
            raise ValueError(f"binding {item!r} is not a valid ref; use "
                             f'{{"table": ..., "column": ...}} or {{"measure": ...}}') from None
        canon = measure_ref(name) if table is None else col_ref(table, name)
        if canon != item:
            raise ValueError(f"binding {item!r} is not canonical; use an object form")
        return item
    raise ValueError(f"binding must be an object, got {type(item).__name__}")


def _load_json_file(ctx: RunContext, vpath: str) -> Any:
    real = resolve_run_path(ctx, vpath)
    if not real.is_file():
        raise ToolError(f"file {vpath!r} not found in the run directory")
    try:
        return json.loads(real.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ToolError(f"{vpath} is not valid JSON (line {exc.lineno}, col {exc.colno}: "
                        f"{exc.msg})") from None
    except UnicodeError:
        raise ToolError(f"{vpath} is not UTF-8 text") from None


def _validation_problems(exc: ValidationError, limit: int = 12) -> str:
    items = []
    for e in exc.errors()[:limit]:
        loc = ".".join(str(x) for x in e.get("loc", ())) or "<root>"
        items.append(f"{loc}: {_short(e.get('msg', ''), 240)}")
    more = len(exc.errors()) - limit
    return "; ".join(items) + (f"; (+{more} more)" if more > 0 else "")


MYSQL_DEFAULT_PORT = 3306


def mysql_server(host: str, port: int | None) -> str:
    """The ``server`` argument of ``MySQL.Database``: ``host`` for the default port,
    ``host:port`` otherwise. Bare IPv6 addresses are bracketed (``[::1]:3307``); a host
    that already carries a port (``host:3310``, ``[::1]:3310``) is kept as given."""
    host = host.strip()
    if port is None or port == MYSQL_DEFAULT_PORT:
        return host
    if host.startswith("["):
        return host if not host.endswith("]") else f"{host}:{port}"
    colons = host.count(":")
    if colons >= 2:  # bare IPv6 literal
        return f"[{host}]:{port}"
    if colons == 1:  # already host:port
        return host
    return f"{host}:{port}"


def load_spec_draft(ctx: RunContext, vpath: str) -> ReportSpec:
    """Read a spec draft (with optional ``include`` parts) and build a valid ReportSpec."""
    data = _load_json_file(ctx, vpath)
    if not isinstance(data, dict):
        raise ToolError("spec draft must be a JSON object")
    includes = data.pop("include", []) or []
    if not isinstance(includes, list):
        raise ToolError("'include' must be a list of paths")
    for inc in includes:
        part = _load_json_file(ctx, inc)
        if not isinstance(part, dict) or "include" in part:
            raise ToolError(f"include {inc!r} must be an object without its own 'include'")
        for key, val in part.items():
            if key not in _SPEC_LIST_KEYS or not isinstance(val, list):
                raise ToolError(f"include {inc!r}: only list keys {list(_SPEC_LIST_KEYS)} allowed")
            existing = data.setdefault(key, [])
            if not isinstance(existing, list):
                raise ToolError(f"{key!r} must be a list")
            existing.extend(val)
    # a "note" on a measure (metric-translator output) is moved into the spec flags
    measures = data.get("measures")
    if isinstance(measures, list):
        flags = data.setdefault("flags", [])
        for m in measures:
            if isinstance(m, dict) and "note" in m:
                note = m.pop("note")
                if note and isinstance(flags, list):
                    flags.append(f"measure {m.get('name')!r}: {note}")
    # host/database are configuration, not the agent's decision
    data["mysql_host"] = mysql_server(ctx.settings.mysql.host, ctx.settings.mysql.port)
    data["mysql_database"] = ctx.settings.mysql.database
    if not data.get("name"):
        dossier = ctx.run_dir / DOSSIER_FILE
        if dossier.is_file():
            data["name"] = json.loads(dossier.read_text(encoding="utf-8")).get("name")
    problems: list[str] = []
    pages = data.get("pages")
    if isinstance(pages, list):
        for p in pages:
            for v in (p.get("visuals") or []) if isinstance(p, dict) else []:
                if not isinstance(v, dict) or not isinstance(v.get("bindings"), dict):
                    continue
                conv: dict[str, list[str]] = {}
                for role, refs in v["bindings"].items():
                    refs = refs if isinstance(refs, list) else [refs]
                    out = []
                    for r in refs:
                        try:
                            out.append(binding_ref(r))
                        except ValueError as exc:
                            problems.append(f"visual {v.get('key')!r} binding {role!r}: {exc}")
                    conv[role] = out
                v["bindings"] = conv
    if problems:
        raise ToolError("; ".join(problems[:10]))
    try:
        return ReportSpec.model_validate(data)
    except ValidationError as exc:
        raise ToolError(f"spec is invalid: {_validation_problems(exc)}") from None


# ---------------------------------------------------------------- validation helper
def _validation_outputs(ctx: RunContext, issues: list, pbip_vpath: str) -> tuple[str, str, str]:
    """(validation.json text, validation.txt text, short summary for the agent)."""
    errors = sum(1 for i in issues if i.severity == "error")
    text = format_issues(issues)
    as_json = _dumps({"pbip": pbip_vpath, "errors": errors, "warnings": len(issues) - errors,
                      "issues": [i.to_dict() for i in issues]})
    lines = text.splitlines()
    shown = [ln for ln in lines[:-1] if ln.startswith("ERROR")][:15] + \
        [ln for ln in lines[:-1] if ln.startswith("WARNING")][:5]
    summary = "\n".join(shown + [lines[-1]]) + f"\n(full list: /{VALIDATION_TXT})"
    return as_json, text, summary


def _validate_and_record(ctx: RunContext, pbip: Path) -> str:
    as_json, text, summary = _validation_outputs(ctx, validate_pbip(pbip), _vpath(ctx, pbip))
    _write_text(ctx, VALIDATION_JSON, as_json)
    _write_text(ctx, VALIDATION_TXT, text)
    return summary


def _commit(ctx: RunContext, build: Path, files: dict[str, str]) -> None:
    """Install ``build/pbip`` as ``/pbip`` and ``files`` (name -> text) as top-level run
    files, all or nothing.

    The texts are first written to staging files inside the hidden build dir (a failure
    there touches nothing). Then the folder swap and the file replaces run; on ANY
    exception from that point the previous ``/pbip`` (kept in ``build/previous``) and the
    previous bytes of every file are restored before the exception propagates."""
    staged: dict[str, Path] = {}
    build_rel = build.relative_to(ctx.run_dir).as_posix()
    for name, text in files.items():
        staged[name] = resolve_run_path(ctx, _write_text(ctx, f"{build_rel}/staged-{name}", text))
    final_dir = ctx.run_dir / PBIP_DIR
    previous = build / "previous"
    old: dict[str, bytes | None] = {}
    for name in files:
        target = ctx.run_dir / name
        old[name] = target.read_bytes() if target.is_file() else None
    had_previous = final_dir.exists()
    installed = False
    try:
        if had_previous:
            os.replace(final_dir, previous)
        os.replace(build / PBIP_DIR, final_dir)
        installed = True
        for name, src in staged.items():
            os.replace(src, ctx.run_dir / name)
    except BaseException:
        _rollback(ctx, build, final_dir, previous, had_previous, installed, old)
        raise


def _rollback(ctx: RunContext, build: Path, final_dir: Path, previous: Path,
              had_previous: bool, installed: bool, old: dict[str, bytes | None]) -> None:
    """Best effort: put the previous ``/pbip`` and files back (see :func:`_commit`)."""
    try:
        if installed and final_dir.exists():
            os.replace(final_dir, build / "rejected")
        if had_previous and previous.exists() and not final_dir.exists():
            os.replace(previous, final_dir)
    except OSError:
        pass
    for name, data in old.items():
        target = ctx.run_dir / name
        try:
            if data is None:
                if target.is_file():
                    target.unlink()
            elif not target.is_file() or target.read_bytes() != data:
                target.write_bytes(data)
        except OSError:
            pass


def compile_spec(ctx: RunContext, spec_path: str, limit: int = MAX_COMPILE_ATTEMPTS) -> str:
    """Draft -> validated spec -> PBIP, committed only when the compiler succeeds.

    The PBIP is compiled and validated in a private build folder inside the run dir
    (hidden from the agent). Only then are ``/pbip``, ``/04_spec.json`` and
    ``/validation.*`` replaced together, so a rejected spec leaves the previous
    consistent state untouched. Only attempts that reach the compiler count against the
    per-run budget; ``limit`` lets subagents stop short of it (one attempt is kept in
    reserve for the orchestrator)."""
    if ctx.compile_attempts >= limit:
        who = "your" if limit >= MAX_COMPILE_ATTEMPTS else "the subagent"
        raise ToolError(f"compile attempt limit reached ({ctx.compile_attempts} of {limit} for "
                        f"{who} budget); stop retrying, flag the remaining problems in "
                        "report_notes.md and return")
    spec = load_spec_draft(ctx, spec_path)
    pairs = [(t.name, c.source_column) for t in spec.tables for c in t.columns]
    warn = ""
    try:
        problems = check_mysql_targets(ctx, pairs)
    except Exception as exc:  # noqa: BLE001
        problems, warn = [], f"WARNING: columns not verified against MySQL ({type(exc).__name__})."
    if problems:
        raise ToolError("spec references MySQL objects that do not exist (never rename a "
                        "table or invent a column; use a placeholder visual and a flag): "
                        + "; ".join(problems[:15]))
    ctx.compile_attempts += 1
    build = Path(tempfile.mkdtemp(dir=ctx.run_dir, prefix=BUILD_PREFIX + "-"))
    try:
        try:
            built = compile_pbip(spec, build / PBIP_DIR)
        except ValueError as exc:
            raise ToolError(f"compiler rejected the spec: {_short(str(exc), 400)}") from None
        final_dir = ctx.run_dir / PBIP_DIR
        final_pbip = final_dir / built.name
        as_json, text, summary = _validation_outputs(ctx, validate_pbip(built),
                                                     _vpath(ctx, final_pbip))
        _commit(ctx, build, {SPEC_FILE: spec.model_dump_json(indent=2),
                             VALIDATION_JSON: as_json, VALIDATION_TXT: text})
    finally:
        shutil.rmtree(build, ignore_errors=True)
    parts = [f"Compiled {_vpath(ctx, final_pbip)} from /{SPEC_FILE} (compile "
             f"{ctx.compile_attempts} of {MAX_COMPILE_ATTEMPTS} per run).", summary]
    notes = report_notes(spec)
    if notes:
        parts.append("Report notes: " + " ".join(notes))
    if warn:
        parts.append(warn)
    return "\n".join(parts)


def _find_pbip(ctx: RunContext, vpath: str) -> Path:
    real = resolve_run_path(ctx, vpath)
    if real.is_file() and real.suffix == ".pbip":
        return real
    if real.is_dir():
        found = sorted(real.glob("*.pbip"))
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise ToolError(f"several .pbip files in {vpath}; pass one explicitly")
    raise ToolError(f"no .pbip found at {vpath}; call compile_pbip_from_spec first")


# ---------------------------------------------------------------- tool factory
def _make(ctx: RunContext, fn, name: str) -> BaseTool:
    secrets = secret_values(ctx.settings)

    def wrapped(**kwargs):
        try:
            out = fn(**kwargs)
        except ToolError as exc:
            out = f"ERROR ({name}): {_short(redact(str(exc), secrets), 2000)}"
        except Exception as exc:  # noqa: BLE001 - never surface tracebacks to the agent
            msg = _short(redact(str(exc), secrets))
            out = f"ERROR ({name}): {type(exc).__name__}: {msg}"
        return redact(str(out), secrets)

    schema = StructuredTool.from_function(func=fn, name=name).args_schema
    return StructuredTool.from_function(
        func=wrapped, name=name, description=" ".join((fn.__doc__ or "").split()),
        args_schema=schema)


def build_tools(ctx: RunContext, interactive: bool = False) -> list[BaseTool]:  # noqa: C901
    """Return the agent's tools bound to ``ctx``. ``ask_user`` / ``confirm_mapping``
    are registered only when ``interactive`` is true."""
    s = ctx.settings

    # ------------------------------------------------------------ MSTR
    def mstr_get_dossier(dossier_id: str) -> str:
        """Fetch the MSTR dossier definition (pages, visualizations, bindings, filters,
        derived-metric formulas, positions) and write the normalised inventory to
        /01_dossier.json (raw bundle under /sources/). Returns paths and a summary."""
        bundle = ctx.mstr.get_dossier_definition(dossier_id)
        raw_path = _write_text(ctx, f"{SOURCES_DIR}/mstr_dossier_bundle.json", _dumps(bundle))
        dossier = normalize_dossier(bundle)
        _write_text(ctx, DOSSIER_FILE, dossier.model_dump_json(indent=2))
        kinds: dict[str, int] = {}
        attrs, metrics = set(), set()
        for p in dossier.pages:
            for v in p.visuals:
                kinds[v.mstr_type] = kinds.get(v.mstr_type, 0) + 1
                attrs |= {f.mstr_id for f in v.rows + v.columns}
                metrics |= {f.mstr_id for f in v.metrics}
        n_filters = sum(len(p.filters) for p in dossier.pages)
        errs = len(bundle.get("errors") or []) if isinstance(bundle, dict) else 0
        return (f"Dossier {dossier.name!r} ({dossier.id}): {len(dossier.pages)} page(s), "
                f"{sum(kinds.values())} visual(s) by type {kinds}, {len(attrs)} attribute(s), "
                f"{len(metrics)} metric(s), {n_filters} page filter(s)/selector(s), "
                f"{len(dossier.prompts)} prompt(s), {len(dossier.datasets)} dataset(s), "
                f"{errs} fetch error(s).\nNormalised inventory: /{DOSSIER_FILE} ; raw bundle: "
                f"{raw_path}")

    def mstr_get_object(object_type: str, object_id: str) -> str:
        """Fetch one MSTR object definition by type (e.g. 'metric', 'attribute',
        'filter', 'report', 'dossier' or a numeric type) and 32-hex ID."""
        obj = ctx.mstr.get_object(object_type, object_id)
        return _emit(ctx, f"mstr_object_{_slug(object_type, object_id)}", obj,
                     f"MSTR {object_type} {object_id}:")

    def mstr_get_lineage(dossier_id: str) -> str:
        """Fetch physical lineage per dataset: the dataset SQL plus which SQL column each
        MSTR attribute form / metric reads. Saved to /sources/mstr_lineage.json; returns
        a summary incl. candidate Snowflake views found in FROM/JOIN clauses."""
        lin = ctx.mstr.get_lineage(dossier_id)
        path = _write_text(ctx, f"{SOURCES_DIR}/mstr_lineage.json", _dumps(lin))
        lines = []
        for ds in lin.get("datasets", []):
            sql = ds.get("sql") or ""
            views = sorted(set(_FROM_RE.findall(sql)))
            amap = ", ".join(f"{a.get('name')}->" + "/".join(
                str(f.get("column")) for f in a.get("forms", [])) for a in ds.get("attributes", []))
            mmap = ", ".join(f"{m.get('name')}->{m.get('column')}" for m in ds.get("metrics", []))
            lines.append(f"- dataset {ds.get('name')!r} ({ds.get('id')}): sql {len(sql)} chars; "
                         f"candidate views (regex, verify): {views}; attributes: {amap}; "
                         f"metrics: {mmap}" + (f"; error: {ds['error']}" if ds.get("error") else ""))
        out = "\n".join(lines)
        if len(out) > INLINE_LIMIT:
            out = out[: INLINE_LIMIT - 200] + "\n... (truncated)"
        return f"Lineage saved to {path}\n{out}"

    # ------------------------------------------------------------ Snowflake
    def _sf_name(name: str, schema_name: str | None):
        return (schema_name, name) if schema_name else name

    def _sf_key(name: str, schema_name: str | None) -> str:
        return f"{schema_name or s.snowflake.schema_ or ''}.{name}".lstrip(".")

    def snowflake_describe(name: str, schema_name: str | None = None) -> str:
        """Describe a Snowflake table/view's columns (name, data_type, nullable). Pass the
        view name and optionally schema_name; names are literal (no dotted parsing)."""
        cols = [_to_jsonable(c) for c in ctx.snowflake.describe(_sf_name(name, schema_name))]
        key = _sf_key(name, schema_name)
        sec = ctx.schemas.setdefault("snowflake", {}).setdefault(key, {})
        sec["columns"] = cols
        _write_text(ctx, SCHEMAS_FILE, _dumps(ctx.schemas))
        return _emit(ctx, f"snowflake_describe_{_slug(key)}", cols,
                     f"Snowflake {key}: {len(cols)} column(s)")

    def snowflake_view_ddl(name: str, schema_name: str | None = None) -> str:
        """Return the Snowflake view definition (GET_DDL) to trace view columns to their
        underlying tables/expressions."""
        ddl = ctx.snowflake.view_ddl(_sf_name(name, schema_name))
        key = _sf_key(name, schema_name)
        ctx.schemas.setdefault("snowflake", {}).setdefault(key, {})["ddl"] = ddl
        _write_text(ctx, SCHEMAS_FILE, _dumps(ctx.schemas))
        return _emit(ctx, f"snowflake_ddl_{_slug(key)}", ddl, f"DDL of {key}:")

    # ------------------------------------------------------------ MySQL
    def mysql_list_tables() -> str:
        """List the tables of the target MySQL datamart."""
        ctx._mysql_tables = None
        tables = _mysql_tables(ctx)
        _record(ctx, "mysql", "", "tables", tables)
        return _emit(ctx, "mysql_tables", tables,
                     f"MySQL database {s.mysql.database!r}: {len(tables)} table(s)")

    def mysql_describe(table: str) -> str:
        """Describe a MySQL datamart table: columns with MySQL type and nullability.
        The table name is literal (exactly as listed by mysql_list_tables)."""
        ctx._mysql_columns.pop(table, None)
        cols = _mysql_columns(ctx, table)
        return _emit(ctx, f"mysql_describe_{_slug(table)}", cols,
                     f"MySQL {table}: {len(cols)} column(s)")

    def mysql_profile(table: str, columns: list[str] | None = None,
                      include_sample: bool = False) -> str:
        """Profile MySQL columns with aggregates only (distinct count, min, max, null
        rate). columns defaults to all (max 40). include_sample=true adds a few raw rows
        only if sampling is enabled in settings (off by default)."""
        names = columns or [c["name"] for c in _mysql_columns(ctx, table)]
        notes = []
        if len(names) > MAX_PROFILE_COLUMNS:
            notes.append(f"profiled first {MAX_PROFILE_COLUMNS} of {len(names)} columns")
            names = names[:MAX_PROFILE_COLUMNS]
        profiles = {}
        if not s.sampling.profiles:
            notes.append("profiling disabled by settings (sampling.profiles=false)")
        else:
            for c in names:
                profiles[c] = _to_jsonable(ctx.mysql.profile(table, c))
            _record(ctx, "mysql", table, "profiles",
                    {**ctx.schemas.get("mysql", {}).get("profiles", {}).get(table, {}), **profiles})
        result: dict[str, Any] = {"profiles": profiles}
        if include_sample:
            if s.sampling.sample_rows <= 0:
                notes.append("row sampling disabled by settings (sampling.sample_rows=0)")
            else:
                result["sample_rows"] = ctx.mysql.sample(table, s.sampling.sample_rows)
        summary = f"MySQL {table} profile" + (f" ({'; '.join(notes)})" if notes else "") + ":"
        return _emit(ctx, f"mysql_profile_{_slug(table)}", result, summary)

    # ------------------------------------------------------------ overrides & mapping
    def get_overrides() -> str:
        """Return the user's mapping overrides (MSTR id or name -> MySQL table/column).
        Overrides always win over your own mapping."""
        if ctx.overrides_path is None:
            return "No overrides file configured."
        ov = load_overrides(ctx.overrides_path)
        return _emit(ctx, "overrides", {k: v.model_dump() for k, v in ov.items()},
                     f"{len(ov)} override(s):")

    def finalize_mapping(draft_path: str = "/" + MAPPING_DRAFT) -> str:
        """Validate the mapping draft (a JSON list of Mapping objects: mstr_id, mstr_name,
        snowflake {table,column}|null, mysql {table,column}|null, confidence
        high|medium|low, evidence [..], flags [..]), apply the user overrides, verify every
        MySQL target exists, and write /03_mapping.json. Targets that do not exist are
        removed and flagged (never fabricated)."""
        data = _load_json_file(ctx, draft_path)
        if isinstance(data, dict) and isinstance(data.get("mappings"), list):
            data = data["mappings"]
        if not isinstance(data, list):
            raise ToolError("mapping draft must be a JSON list of mapping objects")
        maps: list[Mapping] = []
        problems = []
        for i, item in enumerate(data):
            try:
                maps.append(Mapping.model_validate(item))
            except ValidationError as exc:
                problems.append(f"[{i}] {_validation_problems(exc, 4)}")
        if problems:
            raise ToolError("invalid mapping entries: " + "; ".join(problems[:10]))
        if ctx.overrides_path is not None:
            maps = apply_overrides(maps, load_overrides(ctx.overrides_path))
        removed, note = [], ""
        try:
            checked = []
            for m in maps:
                if m.mysql is not None and check_mysql_targets(ctx, [(m.mysql.table, m.mysql.column)]):
                    removed.append(f"{m.mstr_name} ({m.mstr_id}) -> {m.mysql.table}.{m.mysql.column}")
                    m = m.model_copy(update={
                        "mysql": None, "confidence": "low",
                        "flags": m.flags + [f"proposed MySQL target {m.mysql.table}.{m.mysql.column} "
                                            "does not exist in the datamart; unmapped"]})
                checked.append(m)
            maps = checked
        except Exception as exc:  # noqa: BLE001 - MySQL unreachable: keep, but say so
            note = f"WARNING: MySQL targets not verified ({type(exc).__name__})."
        _write_text(ctx, MAPPING_FILE, _dumps([m.model_dump(mode="json") for m in maps]))
        counts = {c: sum(1 for m in maps if m.confidence == c) for c in ("high", "medium", "low")}
        flagged = [m.mstr_name for m in maps if m.flags or m.mysql is None]
        lines = [f"Wrote /{MAPPING_FILE}: {len(maps)} mapping(s), confidence {counts}, "
                 f"{len(flagged)} flagged/unmapped."]
        if removed:
            lines.append("Removed non-existent MySQL targets: " + "; ".join(removed[:20]))
        if note:
            lines.append(note)
        if flagged:
            lines.append("Flagged: " + ", ".join(flagged[:30]))
        return "\n".join(lines)

    # ------------------------------------------------------------ compile & validate
    def compile_pbip_from_spec(spec_path: str = "/" + SPEC_DRAFT) -> str:
        return compile_spec(ctx, spec_path, MAX_COMPILE_ATTEMPTS)

    compile_pbip_from_spec.__doc__ = COMPILE_DOC

    def validate_pbip_tool(path: str = "/" + PBIP_DIR) -> str:
        """Validate the compiled PBIP (JSON schemas, TMDL structure, every visual binding
        resolves to a model column/measure). path: the /pbip folder or a .pbip file."""
        return _validate_and_record(ctx, _find_pbip(ctx, path))

    # ------------------------------------------------------------ interactive
    def ask_user(question: str) -> str:
        """Ask the human a question (interactive runs only) and wait for the answer. Use
        for low-confidence mappings or metrics that cannot be translated faithfully."""
        return "No answer was given; continue with your best guess and flag it."

    def confirm_mapping(mstr_id: str, mstr_name: str, mysql_table: str, mysql_column: str,
                        note: str | None = None) -> str:
        """Propose a mapping for the human to approve/edit/reject (interactive runs only).
        When approved it is saved to the overrides file so later runs reuse it."""
        if ctx.overrides_path is None:
            raise ToolError("no overrides file configured; cannot save the confirmation")
        try:
            problems = check_mysql_targets(ctx, [(mysql_table, mysql_column)])
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"cannot verify the target in MySQL ({type(exc).__name__})") from None
        if problems:
            raise ToolError("; ".join(problems) + "; nothing saved")
        save_override(ctx.overrides_path, mstr_id,
                      OverrideEntry(mysql_table=mysql_table, mysql_column=mysql_column,
                                    note=note or "confirmed interactively"))
        return (f"Saved override {mstr_id} ({mstr_name}) -> {mysql_table}.{mysql_column}; "
                "treat it as high confidence.")

    fns = [mstr_get_dossier, mstr_get_object, mstr_get_lineage, snowflake_describe,
           snowflake_view_ddl, mysql_list_tables, mysql_describe, mysql_profile,
           get_overrides, finalize_mapping, compile_pbip_from_spec, validate_pbip_tool]
    if interactive:
        fns += [ask_user, confirm_mapping]
    return [_make(ctx, fn, fn.__name__) for fn in fns]


def subagent_compile_tool(ctx: RunContext) -> BaseTool:
    """``compile_pbip_from_spec`` for subagents: same name and arguments, but it stops one
    attempt short of the per-run budget so the orchestrator's final compile can run."""

    def compile_pbip_from_spec(spec_path: str = "/" + SPEC_DRAFT) -> str:
        return compile_spec(ctx, spec_path, MAX_COMPILE_ATTEMPTS - 1)

    compile_pbip_from_spec.__doc__ = COMPILE_DOC
    return _make(ctx, compile_pbip_from_spec, "compile_pbip_from_spec")


_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][\w$]*)'
_FROM_RE = re.compile(rf"\b(?:from|join)\s+({_IDENT}(?:\.{_IDENT}){{0,2}})", re.IGNORECASE)

ALL_TOOL_NAMES = (
    "mstr_get_dossier", "mstr_get_object", "mstr_get_lineage", "snowflake_describe",
    "snowflake_view_ddl", "mysql_list_tables", "mysql_describe", "mysql_profile",
    "get_overrides", "finalize_mapping", "compile_pbip_from_spec", "validate_pbip_tool",
    *INTERACTIVE_TOOLS,
)
