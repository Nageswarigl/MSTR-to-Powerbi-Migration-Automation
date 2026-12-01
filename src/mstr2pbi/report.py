"""Render ``REPORT.md`` for a run directory from the canonical run artifacts.

Reads ``01_dossier.json``, ``02_schemas.json``, ``03_mapping.json``, ``04_spec.json``,
``validation.json`` and the agent narrative ``report_notes.md`` (all optional: a missing or
malformed artifact becomes a note in the report, never an exception). Never reads credentials.
Output is deterministic (no timestamps), UTF-8, LF, written atomically.

Markdown safety: table cells escape ``|``, backslashes, HTML and newlines; fenced blocks use a
fence longer than any backtick run inside; agent-authored text is untrusted, so it is
redacted, HTML-escaped, stripped of heading markers and rendered inside a block quote.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from mstr2pbi import __version__
from mstr2pbi.compile import pbir
from mstr2pbi.models import Dossier, FieldRef, Mapping, ReportSpec
from mstr2pbi.validate import Issue, format_issues

REPORT_FILE = "REPORT.md"
DOSSIER_FILE = "01_dossier.json"
SCHEMAS_FILE = "02_schemas.json"
MAPPING_FILE = "03_mapping.json"
SPEC_FILE = "04_spec.json"
NOTES_FILE = "report_notes.md"
VALIDATION_FILE = "validation.json"
DESKTOP_VERSION = "2.159.1231.0"
MAX_NOTES_CHARS = 20000
MAX_LINE_CHARS = 2000

_PEM = re.compile(r"-----BEGIN [A-Z ]*-----.*?(?:-----END [A-Z ]*-----|\Z)", re.S)
_KEYVAL = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
    r"(\s*[:=]\s*)(?:\"[^\"\n]*\"|'[^'\n]*'|\S+)")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")


# ---------------------------------------------------------------- text safety
_SECRETS: list[str] = []   # explicit secret values for the current render (set by render_report)
_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
_LINESEP = re.compile("[\u2028\u2029\x85]")


def _strip_controls(text: str, keep_newlines: bool = False) -> str:
    """Drop C0/DEL controls, bidi overrides and zero-width characters (U+200B-U+200D,
    U+2060, U+FEFF); line separators become newline or space."""
    text = _LINESEP.sub("\n" if keep_newlines else " ", text)
    if keep_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0b", "\n") \
            .replace("\x0c", "\n")
    else:
        text = re.sub("[\t\n\r\x0b\x0c]", " ", text)
    return _CTRL.sub("", text)


def _redact_text(text: str, secrets: list[str] | None = None) -> str:
    """Explicit secret values, then common secret shapes (PEM blocks, key=value, URL userinfo)."""
    for s in sorted({s for s in (_SECRETS if secrets is None else secrets) if s},
                    key=len, reverse=True):
        text = text.replace(s, "***")
    text = _PEM.sub("***", text)
    text = _URL_USERINFO.sub(r"\1***@", text)
    return _KEYVAL.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)


def _clean(s: Any, keep_newlines: bool = False) -> str:
    """Single choke point for artifact-derived text: controls stripped, then redacted
    (before any markdown/HTML escaping so secrets containing | < & \\ still match)."""
    return _redact_text(_strip_controls(str(s), keep_newlines))


def _html(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _one_line(s: Any) -> str:
    return " ".join(_clean(s).split())


def _links(s: str) -> str:
    """Neutralise markdown links/images in untrusted text."""
    return s.replace("[", "\\[").replace("]", "\\]")


def cell(s: Any) -> str:
    """Safe markdown table cell: single line, no raw HTML/links, escaped ``|`` and ``\\``."""
    t = _links(_html(_one_line(s)).replace("\\", "\\\\")).replace("|", "\\|")
    return t if t else " "


def code(s: Any) -> str:
    """Inline code span (safe for backticks inside)."""
    t = _one_line(s)
    n = max([len(m) for m in re.findall(r"`+", t)] + [0]) + 1
    tick = "`" * n
    pad = " " if t.startswith("`") or t.endswith("`") or not t else ""
    return f"{tick}{pad}{t}{pad}{tick}"


def fenced(text: str, lang: str = "") -> str:
    text = _clean(text, keep_newlines=True)
    n = max([len(m) for m in re.findall(r"`+", text)] + [2]) + 1
    fence = "`" * max(n, 3)
    return f"{fence}{lang}\n{text}\n{fence}"


def inline(s: Any) -> str:
    """Untrusted/free text on one line (HTML-escaped, links/heading markers neutralised)."""
    t = _links(_html(_one_line(s)))
    return ("\\" + t) if t[:1] in "#>" else t


def quote_untrusted(text: str, secrets: list[str]) -> str:
    """Render agent-authored free text as a block quote that cannot alter the document."""
    text = _clean(text, keep_newlines=True)
    truncated = len(text) > MAX_NOTES_CHARS
    text = text[:MAX_NOTES_CHARS]
    out: list[str] = []
    for line in text.split("\n"):
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + " ..."
        line = _links(_html(line))
        m = re.match(r"\s*#+\s*(.*)$", line)
        if m:
            line = f"**{m.group(1)}**" if m.group(1).strip() else ""
        out.append(("> " + line).rstrip())
    if truncated:
        out += [">", f"> (notes truncated at {MAX_NOTES_CHARS} characters)"]
    return "\n".join(out)


# ---------------------------------------------------------------- loading
MAX_READ_BYTES = 5 * 1024 * 1024


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _read_text(path: Path) -> tuple[str | None, str | None]:
    if not path.is_file():
        return None, f"`{path.name}` is not available (file not found)."
    if not _inside(path, path.parent):
        return None, f"`{path.name}` could not be read (resolves outside the run directory)."
    try:
        if path.stat().st_size > MAX_READ_BYTES:
            return None, (f"`{path.name}` is too large (over {MAX_READ_BYTES // (1024 * 1024)} "
                          "MB); ignored.")
        return path.read_text(encoding="utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"`{path.name}` could not be read ({type(exc).__name__})."


def _read_json(path: Path) -> tuple[Any, str | None]:
    text, note = _read_text(path)
    if text is None:
        return None, note
    try:
        return json.loads(text), None
    except (ValueError, RecursionError):
        return None, f"`{path.name}` is malformed (not valid JSON); its content was ignored."


def _load_model(path: Path, cls: type) -> tuple[Any, str | None]:
    data, note = _read_json(path)
    if note:
        return None, note
    try:
        return cls.model_validate(data), None
    except ValidationError:
        return None, f"`{path.name}` is malformed (does not match the expected structure); ignored."


def _load_mappings(path: Path) -> tuple[list[Mapping] | None, str | None]:
    data, note = _read_json(path)
    if note:
        return None, note
    if isinstance(data, dict) and isinstance(data.get("mappings"), list):
        data = data["mappings"]
    if not isinstance(data, list):
        return None, f"`{path.name}` is malformed (expected a JSON array of mappings); ignored."
    maps, bad = [], 0
    for item in data:
        try:
            maps.append(Mapping.model_validate(item))
        except ValidationError:
            bad += 1
    return maps, (f"`{path.name}`: {bad} malformed mapping entr{'y' if bad == 1 else 'ies'} "
                  "skipped." if bad else None)


def _load_issues(path: Path) -> tuple[list[Issue] | None, str | None]:
    data, note = _read_json(path)
    if note:
        return None, note
    raw = data.get("issues") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return None, f"`{path.name}` is malformed (no issues list); ignored."
    issues = []
    for i in raw:
        if isinstance(i, dict) and i.get("severity") in ("error", "warning"):
            issues.append(Issue(i["severity"], str(i.get("path", "")), str(i.get("message", ""))))
    return sorted(issues), None


# ---------------------------------------------------------------- helpers
def _fields(d: Dossier | None) -> dict[str, FieldRef]:
    out: dict[str, FieldRef] = {}
    if d:
        for p in d.pages:
            for v in p.visuals:
                for f in (*v.rows, *v.columns, *v.metrics):
                    out.setdefault(f.mstr_id, f)
    return out


def _sorted_maps(maps: list[Mapping]) -> list[Mapping]:
    return sorted(maps, key=lambda m: (m.mstr_name.casefold(), m.mstr_name, m.mstr_id))


def _target(c: Any) -> str:
    return f"{c.table}.{c.column}" if c else ""


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("mstr2pbi")
    except Exception:  # noqa: BLE001
        return __version__


def _find_pbip(run_dir: Path, spec: ReportSpec | None) -> str:
    found = sorted(p for p in (run_dir / "pbip").glob("*.pbip") if _inside(p, run_dir)) \
        if (run_dir / "pbip").is_dir() else []
    if found:
        return found[0].relative_to(run_dir).as_posix()
    return "pbip/<name>.pbip" if spec is None else f"pbip/{spec.name}.pbip (not found)"


def _table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(" --- " for _ in headers) + "|"]
    lines += ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows]
    return lines


def _flag_items(spec, maps, dossier) -> list[tuple[str, str]]:
    """(category, text) for every flagged thing, in deterministic order."""
    items: list[tuple[str, str]] = []
    for p in (dossier.pages if dossier else []):
        for v in p.visuals:
            err = v.raw.get("fetch_error") if isinstance(v.raw, dict) else None
            if err:
                items.append(("MSTR fetch error",
                              f"{p.name} / {v.name or v.key} (key {v.key}): the visualization "
                              f"definition could not be fetched ({err}); its bindings are "
                              "unknown - re-run the migration or rebuild it by hand"))
    if spec:
        items += [("Spec flag", f) for f in spec.flags]
        items += [("Compiler note", n) for n in pbir.report_notes(spec)]
        mtypes = {v.key: v.mstr_type for p in dossier.pages for v in p.visuals} if dossier else {}
        for p in spec.pages:
            for v in p.visuals:
                if v.placeholder:
                    orig = mtypes.get(v.key, "unknown MSTR type")
                    items.append(("Placeholder visual",
                                  f"{p.name} / {v.title or v.key} (key {v.key}), original MSTR "
                                  f"type: {orig}; rebuild by hand"))
        items += [("Flagged measure", f"{m.name} (table {m.table})")
                  for m in spec.measures if m.flagged]
    if maps:
        for m in _sorted_maps(maps):
            items += [("Mapping flag", f"{m.mstr_name} ({m.mstr_id}): {f}") for f in m.flags]
            if m.mysql is None:
                items.append(("Unmapped MSTR object",
                              f"{m.mstr_name} ({m.mstr_id}) has no MySQL target"))
    return items


# ---------------------------------------------------------------- sections
def _summary(name, spec, dossier, maps, issues, items, notes) -> list[str]:
    L = ["## Summary", ""]
    if dossier:
        L.append(f"- Dossier: {inline(dossier.name)} (id {code(dossier.id)})")
    elif spec:
        L.append(f"- Report: {inline(spec.name)} (dossier details not available)")
    else:
        L.append("- Dossier: not available")
    if spec:
        pages = len(spec.pages)
        vis = [v for p in spec.pages for v in p.visuals]
        L.append(f"- Pages: {pages}; visuals: {len(vis)} "
                 f"(placeholders: {sum(1 for v in vis if v.placeholder)})")
        L.append(f"- Measures: {len(spec.measures)} "
                 f"(flagged: {sum(1 for m in spec.measures if m.flagged)}); "
                 f"tables: {len(spec.tables)}")
    elif dossier:
        L.append(f"- Pages: {len(dossier.pages)}; visuals: "
                 f"{sum(len(p.visuals) for p in dossier.pages)} (spec not available)")
    f = _fields(dossier)
    if dossier:
        attrs = sum(1 for x in f.values() if x.kind == "attribute")
        L.append(f"- MSTR fields used: {attrs} attribute(s), {len(f) - attrs} metric(s)")
    if maps is not None:
        c = {k: sum(1 for m in maps if m.confidence == k) for k in ("high", "medium", "low")}
        L.append(f"- Mappings: {len(maps)} (high {c['high']}, medium {c['medium']}, "
                 f"low {c['low']})")
    else:
        L.append("- Mappings: not available")
    L.append(f"- Flagged items: {len(items)}")
    if issues is not None:
        e = sum(1 for i in issues if i.severity == "error")
        L.append(f"- Validation: {e} error(s), {len(issues) - e} warning(s)")
    else:
        L.append("- Validation: not available")
    L.append("- Opens in Desktop: not yet verified - see the manual-verification checklist")
    L.append("")
    L += notes
    return L


def _data_gathered(dossier, spec, schemas) -> list[str]:
    L = ["## Data gathered", "", "### Dossier inventory", ""]
    if dossier is None:
        L += ["Dossier inventory not available (see notes above).", ""]
    else:
        sv = {v.key: (p, v) for p in (spec.pages if spec else []) for v in p.visuals}
        rows, seen = [], set()
        for p in dossier.pages:
            for v in p.visuals:
                seen.add(v.key)
                sp = sv.get(v.key)
                pbi = (sp[1].kind + (" (placeholder)" if sp[1].placeholder else "")
                       if sp else "not in spec")
                flds = "; ".join(f"{lbl}: {', '.join(x.name for x in fl)}" for lbl, fl in
                                 (("Rows", v.rows), ("Columns", v.columns),
                                  ("Metrics", v.metrics)) if fl)
                rows.append([p.name, v.key, v.name, v.mstr_type, pbi, flds])
        for key in sorted(k for k in sv if k not in seen):
            p, v = sv[key]
            rows.append([p.name, key, v.title, "unknown", v.kind +
                         (" (placeholder)" if v.placeholder else ""), ""])
        if rows:
            L += _table(["Page", "Visual key", "Visual", "MSTR type", "Power BI visual",
                         "Fields"], rows)
        else:
            L.append("The dossier has no visuals.")
        L += ["", f"Pages: {len(dossier.pages)}; datasets: {len(dossier.datasets)}; "
              f"filters: {len(dossier.filters)}; prompts: {len(dossier.prompts)}.", ""]
    L += ["### Schemas used", ""]
    if not isinstance(schemas, dict):
        L += ["Schema facts not available (see notes above).", ""]
        return L
    sf = schemas.get("snowflake") if isinstance(schemas.get("snowflake"), dict) else {}
    my = schemas.get("mysql") if isinstance(schemas.get("mysql"), dict) else {}
    roles = {t.name: t.role for t in spec.tables} if spec else {}
    rows = []
    for key in sorted(sf):
        cols = sf[key].get("columns") if isinstance(sf[key], dict) else None
        rows.append(["Snowflake view", key, len(cols) if isinstance(cols, list) else "?", ""])
    mcols = my.get("columns") if isinstance(my.get("columns"), dict) else {}
    for key in sorted(mcols):
        cols = mcols[key]
        rows.append(["MySQL table", key, len(cols) if isinstance(cols, list) else "?",
                     roles.get(key, "")])
    if rows:
        L += _table(["Source", "Name", "Columns", "Role in model"], rows)
    else:
        L.append("No schema facts were recorded.")
    if isinstance(my.get("tables"), list):
        L += ["", f"MySQL database {code(my.get('database', ''))} lists {len(my['tables'])} "
              "table(s)."]
    if spec and spec.tables:
        L += ["", "Model tables:", ""]
        L += _table(["Table", "Role", "Columns"], [[t.name, t.role, len(t.columns)]
                                                    for t in spec.tables])
    L.append("")
    return L


def _mappings_with_kinds(maps, kinds) -> list[str]:
    L = ["## Mappings", ""]
    if maps is None:
        return L + ["Mappings not available (see notes above).", ""]
    hdr = ["MSTR object", "Kind", "Snowflake column", "MySQL table.column", "Confidence",
           "Evidence", "Flags"]

    def row(m: Mapping) -> list[Any]:
        return [m.mstr_name, kinds.get(m.mstr_id, ""), _target(m.snowflake), _target(m.mysql),
                m.confidence, "; ".join(m.evidence), "; ".join(m.flags)]
    ordered = _sorted_maps(maps)
    low = [m for m in ordered if m.confidence == "low"]
    L += ["### Needs review", ""]
    if low:
        L += ["Low-confidence mappings (verify each against the datamart):", ""]
        L += _table(hdr, [row(m) for m in low])
    else:
        L.append("No low-confidence mappings.")
    L += ["", "### All mappings", ""]
    L += _table(hdr, [row(m) for m in ordered]) if ordered else ["No mappings."]
    L.append("")
    return L


def _dax(spec, formulas, names) -> list[str]:
    L = ["## DAX translations", ""]
    if spec is None:
        return L + ["Spec not available (see notes above); no measures to list.", ""]
    if not spec.measures:
        return L + ["The spec defines no measures.", ""]
    for m in sorted(spec.measures, key=lambda m: (m.table.casefold(), m.name.casefold(),
                                                  m.table, m.name)):
        L += [f"### {inline(m.name)}" + (" - NEEDS REVIEW" if m.flagged else ""), "",
              f"- Table: {code(m.table)}"]
        src = formulas.get(m.source_mstr_id) if m.source_mstr_id else None
        if m.source_mstr_id:
            L.append(f"- Source MSTR object: {inline(names.get(m.source_mstr_id, ''))} "
                     f"(id {code(m.source_mstr_id)})")
        if src:
            L.append(f"- Source MSTR formula: {code(src)}")
        elif m.source_mstr_id:
            L.append("- Source MSTR formula: not available in the dossier artifact")
        L += ["", fenced(m.dax, "dax"), ""]
    return L


def _assumptions(spec, maps, notes_text, secrets) -> list[str]:
    L = ["## Assumptions", ""]
    n = 0
    if spec:
        for f in spec.flags:
            n += 1
            L.append(f"- Spec: {inline(_redact_text(f, secrets))}")
    for m in _sorted_maps(maps or []):
        for f in m.flags:
            n += 1
            L.append(f"- Mapping {inline(m.mstr_name)}: {inline(_redact_text(f, secrets))}")
    if not n:
        L.append("No flags or assumptions were recorded in the spec or mapping.")
    L += ["", "### Agent narrative", ""]
    if notes_text is None or not notes_text.strip():
        L.append("No agent narrative (`report_notes.md`) was provided.")
    else:
        L += ["The text below was written by the migration agent and is shown as quoted, "
              "untrusted text.", "", quote_untrusted(notes_text, secrets)]
    L.append("")
    return L


def _flagged(items, issues, secrets) -> list[str]:
    L = ["## Unmapped/flagged items", ""]
    if items:
        order = ["MSTR fetch error", "Spec flag", "Compiler note", "Placeholder visual", "Flagged measure",
                 "Mapping flag", "Unmapped MSTR object"]
        rows = [[c, _redact_text(t, secrets)] for c, t in
                sorted(items, key=lambda it: order.index(it[0]))]
        L += _table(["Category", "Item"], rows)
    else:
        L.append("No flagged or unmapped items.")
    L += ["", "### Validator results", ""]
    if issues is None:
        L.append("Validator results not available (see notes above).")
    else:
        L.append(fenced(_redact_text(format_issues(issues), secrets)))
    L.append("")
    return L


def _implementation(spec) -> list[str]:
    L = ["## Implementation details", "",
         "Pipeline stages and artifacts (all in the run directory):", ""]
    L += _table(["Stage", "Artifact"], [
        ["Dossier extraction (normalised)", DOSSIER_FILE],
        ["Source schema facts (Snowflake, MySQL)", SCHEMAS_FILE],
        ["Mapping MSTR objects to MySQL columns", MAPPING_FILE],
        ["Report spec (tables, measures, pages)", SPEC_FILE],
        ["Compiled PBIP project", "pbip/"],
        ["Validation results", f"{VALIDATION_FILE}, validation.txt"],
        ["Agent narrative", NOTES_FILE],
        ["This report", REPORT_FILE]])
    L += ["", f"- Tool version: mstr2pbi {_version()}",
          f"- Target: Power BI Desktop {DESKTOP_VERSION} (PBIP / PBIR format)",
          f"- Schema versions: report {pbir.REPORT_SCHEMA_VERSION}, "
          f"page {pbir.PAGE_SCHEMA_VERSION}, pages {pbir.PAGES_SCHEMA_VERSION}, "
          f"visual {pbir.VISUAL_SCHEMA_VERSION}, definition.pbir {pbir.PBIR_SCHEMA_VERSION}, "
          f"version {pbir.VERSION_SCHEMA_VERSION}",
          "- Storage mode: Import",
          "- Data source: MySQL via the MySQL connector (MySQL Connector/NET must be installed "
          "on the Desktop machine); the project stores host and database only, never user or "
          "password"]
    if spec:
        L.append(f"- MySQL host/database: {code(spec.mysql_host)} / {code(spec.mysql_database)}")
        L.append(f"- Relationships: {len(spec.relationships)}")
    L.append("")
    return L


def _checklist(spec, maps, run_dir, items) -> list[str]:
    pbip = _find_pbip(run_dir, spec)
    L = ["## Manual-verification checklist", "",
         "- [ ] Install MySQL Connector/NET on the Power BI Desktop machine",
         f"- [ ] Open {code(pbip)} (relative to the run directory) in Power BI Desktop 2.159",
         "- [ ] Provide the MySQL credentials when prompted (the project stores host/database "
         "only, never user/password)",
         "- [ ] Refresh the data and confirm every table loads"]
    ph = [(p.name, v) for p in (spec.pages if spec else []) for v in p.visuals if v.placeholder]
    for pg, v in ph:
        L.append(f"- [ ] Check placeholder visual {inline(v.title or v.key)} on page "
                 f"{inline(pg)} (key {code(v.key)}) and rebuild it by hand")
    if not ph:
        L.append("- [ ] Check each placeholder visual (none were generated)")
    for m in (spec.measures if spec else []):
        if m.flagged:
            L.append(f"- [ ] Review flagged measure {inline(m.name)} (table {code(m.table)})")
    for m in _sorted_maps([m for m in (maps or []) if m.confidence == "low" or m.flags
                           or m.mysql is None]):
        L.append(f"- [ ] Review mapping {inline(m.mstr_name)} ({code(m.mstr_id)})")
    L += ["- [ ] Compare key numbers against MicroStrategy for a few metrics",
          "- [ ] Publish manually (this tool never publishes)", ""]
    return L


# ---------------------------------------------------------------- entry point
def render_report(run_dir: Path, secrets: list[str] | None = None) -> Path:
    """Write ``<run_dir>/REPORT.md`` from the run artifacts and return its path.

    ``secrets`` optionally lists secret values to scrub from the output (the artifacts are
    already redacted by the agent tools; this is a second line of defence)."""
    run_dir = Path(run_dir)
    secrets = list(secrets or [])
    _SECRETS[:] = secrets
    try:
        return _render(run_dir, secrets)
    finally:
        _SECRETS.clear()


def _render(run_dir: Path, secrets: list[str]) -> Path:
    notes: list[str] = []
    dossier, n1 = _load_model(run_dir / DOSSIER_FILE, Dossier)
    schemas, n2 = _read_json(run_dir / SCHEMAS_FILE)
    maps, n3 = _load_mappings(run_dir / MAPPING_FILE)
    spec, n4 = _load_model(run_dir / SPEC_FILE, ReportSpec)
    issues, n5 = _load_issues(run_dir / VALIDATION_FILE)
    notes_text, n6 = _read_text(run_dir / NOTES_FILE)
    if n2 is None and not isinstance(schemas, dict):
        schemas, n2 = None, f"`{SCHEMAS_FILE}` is malformed (expected an object); ignored."
    # missing agent notes and validation are optional: only 01..04 and malformed files are noted
    problems = [n for n in (n1, n2, n3, n4) if n]
    if n5 and "not found" not in n5:
        problems.append(n5)
    if n6 and "not found" not in n6:
        problems.append(n6)
    if problems:
        notes = ["Notes on missing or unreadable artifacts:", ""] + \
                [f"- {p}" for p in problems] + [""]

    fields = _fields(dossier)
    kinds = {k: f.kind for k, f in fields.items()}
    formulas = {k: f.formula for k, f in fields.items() if f.formula}
    names = {k: f.name for k, f in fields.items()}
    title = spec.name if spec else (dossier.name if dossier else run_dir.name)
    items = _flag_items(spec, maps, dossier)

    L: list[str] = [f"# Migration report: {inline(title)}", ""]
    L += _summary(title, spec, dossier, maps, issues, items, notes)
    L += _data_gathered(dossier, spec, schemas)
    L += _mappings_with_kinds(maps, kinds)
    L += _dax(spec, formulas, names)
    L += _assumptions(spec, maps, notes_text, secrets)
    L += _flagged(items, issues, secrets)
    L += _implementation(spec)
    L += _checklist(spec, maps, run_dir, items)
    text = "\n".join(L).rstrip("\n") + "\n"
    for sec in sorted({x for x in secrets if x}, key=len, reverse=True):  # safety net
        text = text.replace(sec, "***")

    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / REPORT_FILE
    fd, tmp = tempfile.mkstemp(dir=run_dir, prefix=".REPORT-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, out)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return out
