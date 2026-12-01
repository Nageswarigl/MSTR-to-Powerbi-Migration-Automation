"""Validate a generated PBIP: JSON schemas, TMDL structure, and visual-to-model bindings.

``validate_pbip(pbip)`` never raises and never executes anything from the files; every problem
(missing, unreadable, malformed) becomes an :class:`Issue`. Issues are sorted by path, message.

Checks
  1. the ``.pbip`` references an existing report folder; ``definition.pbir`` byPath resolves to
     a semantic model folder that contains ``definition.pbism`` and ``definition/model.tmdl``;
  2. every JSON file with a ``$schema`` is validated against the vendored Microsoft schema;
  3. every ``.tmdl`` file passes a self-contained structural check (tab indentation, nesting,
     known keywords, property syntax, name quoting, closed quotes and ``` fences);
  4. every visual field binding names a declared table and column/measure (raw names, so TMDL
     quoting is undone; matching is case-insensitive like the engine);
  5. relationships and ``ref table`` lines reference declared tables/columns;
  6. warnings: placeholder visuals, measures marked needs-review, tables without columns,
     pages without visuals.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Literal

SCHEMA_ROOT = Path(__file__).resolve().parent / "schemas"
SCHEMA_BASE = "https://developer.microsoft.com/json-schemas/"
PLACEHOLDER_ANNOTATION = "MSTR2PBI_Placeholder"
NEEDS_REVIEW_ANNOTATION = "MSTR2PBI_NeedsReview"
_JSON_SUFFIXES = {".json", ".pbir", ".pbism", ".pbip"}
_MAX_SCHEMA_ERRORS = 10
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES = 5000
# files the compiler always writes: a missing $schema is an error for these
_SCHEMA_REQUIRED_NAMES = {"definition.pbir", "definition.pbism", ".platform", "report.json",
                          "version.json", "pages.json", "page.json", "visual.json"}


@dataclass(frozen=True, order=True)
class Issue:
    severity: Literal["error", "warning"]
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def format_issues(issues: Iterable[Issue]) -> str:
    """Human-readable listing (one line per issue plus a summary line)."""
    items = list(issues)
    lines = [f"{i.severity.upper()} {i.path}: {i.message}" for i in items]
    errors = sum(1 for i in items if i.severity == "error")
    lines.append(f"{errors} error(s), {len(items) - errors} warning(s)" if items
                 else "No issues found.")
    return "\n".join(lines)


# ---------------------------------------------------------------- JSON schema support
@lru_cache(maxsize=1)
def _registry() -> Any:
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT7
    resources = []
    for p in sorted(SCHEMA_ROOT.rglob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        res = Resource.from_contents(doc, default_specification=DRAFT7)
        # path-derived URL (what relative $refs resolve to) and the $id (schema-embedded quirk)
        resources.append((SCHEMA_BASE + p.relative_to(SCHEMA_ROOT).as_posix(), res))
        if "$id" in doc:
            resources.append((doc["$id"], res))
    return Registry().with_resources(resources)


@lru_cache(maxsize=None)
def _validator(url: str) -> Any | None:
    from jsonschema import Draft7Validator
    if not url.startswith(SCHEMA_BASE):
        return None
    schema_file = SCHEMA_ROOT / url[len(SCHEMA_BASE):]
    if ".." in url or not schema_file.is_file():
        return None
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    return Draft7Validator(schema, registry=_registry())


def _short(text: str, limit: int = 200) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


# ---------------------------------------------------------------- TMDL structural parser
_TOP_KEYWORDS = {"database", "model", "table", "relationship", "ref", "expression", "culture",
                 "role", "perspective", "dataSource", "queryGroup", "function", "createOrReplace"}
_OBJECT_KEYWORDS = _TOP_KEYWORDS | {
    "column", "measure", "partition", "annotation", "hierarchy", "level", "tablePermission",
    "calculationGroup", "calculationItem", "kpi", "variation", "extendedProperty", "refreshPolicy",
    "linguisticMetadata", "member", "perspectiveTable", "perspectiveColumn", "perspectiveMeasure",
    "perspectiveHierarchy", "excludedArtifact", "changedProperty"}
_PARENT_OF = {"column": {"table"}, "measure": {"table"}, "partition": {"table"},
              "hierarchy": {"table"}, "level": {"hierarchy"}}
_NAMELESS = {"database", "model", "createOrReplace", "linguisticMetadata", "refreshPolicy",
             "calculationGroup"}
_REF_KINDS = {"table", "role", "culture", "perspective", "expression", "dataSource", "queryGroup"}
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class _Err(Exception):
    pass


def _read_name(text: str, dotted: bool = False) -> tuple[str, str]:
    """Parse one (possibly quoted) name at the start of ``text`` -> (raw name, remainder)."""
    if not text:
        raise _Err("missing name")
    if text[0] == "'":
        out, i = [], 1
        while i < len(text):
            ch = text[i]
            if ch == "'":
                if text[i + 1 : i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out), text[i + 1 :]
            out.append(ch)
            i += 1
        raise _Err("unbalanced quote in name")
    m = re.match(r"[^\s=:.]+" if dotted else r"[^\s=:]+", text)
    if not m:
        raise _Err("missing name")
    bare = m.group(0)
    if "'" in bare:
        raise _Err(f"misplaced quote in name {bare!r}")
    if "." in bare:
        raise _Err(f"name {bare!r} contains '.' and must be quoted")
    return bare, text[m.end():]


def _read_dotted(text: str) -> list[str]:
    parts: list[str] = []
    rest = text.strip()
    while True:
        name, rest = _read_name(rest, dotted=True)
        parts.append(name)
        if rest.startswith("."):
            rest = rest[1:]
            continue
        if rest.strip():
            raise _Err(f"unexpected text after reference: {_short(rest, 40)!r}")
        return parts


def _check_value(value: str) -> None:
    """Quoted (``"``) text property values must be closed; ``""`` is an escaped quote."""
    if value.startswith('"'):
        i = 1
        while i < len(value):
            if value[i] == '"':
                if value[i + 1 : i + 2] == '"':
                    i += 2
                    continue
                if value[i + 1 :].strip():
                    raise _Err("unexpected text after closing quote")
                return
            i += 1
        raise _Err("unbalanced quote in property value")


@dataclass
class _Symbols:
    tables: dict[str, dict[str, Any]]  # casefold name -> {name, columns, measures, file, line}
    relationships: list[tuple[str, int, str | None, str | None]]
    refs: list[tuple[str, int, str]]
    warnings: list[Issue]
    measure_names: dict[str, str] = field(default_factory=dict)


def _parse_tmdl(text: str, rel: str, sym: _Symbols) -> list[Issue]:
    issues: list[Issue] = []

    def err(line: int, msg: str) -> None:
        issues.append(Issue("error", rel, f"line {line}: {msg}"))

    lines = text.replace("\r\n", "\n").split("\n")
    stack: list[tuple[int, str, str]] = []  # (depth, keyword, name)
    last_depth = -1
    cur_table: dict[str, Any] | None = None
    cur_rel: list[Any] | None = None
    i, n = 0, len(lines)
    while i < n:
        raw = lines[i]
        lineno = i + 1
        i += 1
        if not raw.strip():
            continue
        lead = raw[: len(raw) - len(raw.lstrip(" \t\v\f"))]
        if lead.strip("\t"):
            err(lineno, "indentation must use tabs only (found spaces or other whitespace)")
            continue
        depth = len(lead)
        body = raw[depth:]
        if body.startswith("///") or body.startswith("//"):
            continue
        if depth > last_depth + 1:
            err(lineno, f"inconsistent indentation: {depth} tabs under a line indented "
                        f"{max(last_depth, 0)} (a child must be exactly one tab deeper)")
            depth = last_depth + 1
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if depth == 0:
            cur_table = None
            cur_rel = None
        m = _WORD.match(body)
        if not m:
            err(lineno, f"unrecognised line {_short(body, 40)!r}")
            last_depth = depth
            continue
        kw = m.group(0)
        rest = body[m.end():]
        parent = stack[-1] if stack else None
        if depth > 0 and parent is None:
            err(lineno, "indented line without a parent object")
        if parent is not None and parent[1] == "<valued>":
            err(lineno, f"property {parent[2]!r} cannot have children")
        expr_rest: str | None = None
        node_kind, node_name = "<property>", kw
        try:
            if kw in _OBJECT_KEYWORDS and (depth > 0 or kw in _TOP_KEYWORDS) and \
                    not (kw == "expression" and depth > 0) and \
                    (rest[:1] in (" ", "\t", "") ):
                if depth == 0 and kw not in _TOP_KEYWORDS:
                    raise _Err(f"unknown top-level keyword {kw!r}")
                node_kind = kw
                r = rest.strip()
                if kw == "ref":
                    sub = _WORD.match(r)
                    if not sub or sub.group(0) not in _REF_KINDS:
                        raise _Err("ref must be followed by table, role, culture, perspective, ...")
                    name, after = _read_name(r[sub.end():].strip())
                    node_name = name
                    if sub.group(0) == "table":
                        sym.refs.append((rel, lineno, name))
                elif kw in _NAMELESS and (not r or r[0] in "=:"):
                    name, after = kw, r
                elif not r:
                    if kw in _NAMELESS:
                        name, after = kw, ""
                    else:
                        raise _Err(f"{kw} requires a name")
                else:
                    name, after = _read_name(r)
                    node_name = name
                after = after.strip()
                if after:
                    if after[0] != "=":
                        raise _Err(f"unexpected text after name: {_short(after, 40)!r} "
                                   "(names containing spaces or symbols must be quoted)")
                    expr_rest = after[1:].strip()
                allowed = _PARENT_OF.get(kw)
                if allowed and (parent is None or parent[1] not in allowed):
                    raise _Err(f"{kw} must be nested directly under {'/'.join(sorted(allowed))}")
                # symbol table
                if kw == "table" and depth == 0:
                    cur_table = {"name": name, "columns": {}, "measures": {}, "file": rel,
                                 "line": lineno, "hier": {}}
                    if name.casefold() in sym.tables:
                        first = sym.tables[name.casefold()]
                        err(lineno, f"duplicate table {name!r} (also declared in "
                                    f"{first['file']} line {first['line']})")
                    else:
                        sym.tables[name.casefold()] = cur_table
                elif kw == "column" and cur_table is not None:
                    key = name.casefold()
                    if key in cur_table["columns"]:
                        err(lineno, f"duplicate column {name!r} in table {cur_table['name']!r}")
                    elif key in cur_table["measures"]:
                        err(lineno, f"column {name!r} has the same name as a measure in "
                                    f"table {cur_table['name']!r}")
                    cur_table["columns"].setdefault(key, name)
                elif kw == "measure" and cur_table is not None:
                    key = name.casefold()
                    if key in cur_table["columns"]:
                        err(lineno, f"measure {name!r} has the same name as a column in "
                                    f"table {cur_table['name']!r}")
                    if key in sym.measure_names:
                        err(lineno, f"duplicate measure {name!r} (also in table "
                                    f"{sym.measure_names[key]!r})")
                    else:
                        sym.measure_names[key] = cur_table["name"]
                    cur_table["measures"].setdefault(key, name)
                elif kw == "hierarchy" and cur_table is not None:
                    cur_table["hier"][name.casefold()] = name
                elif kw == "relationship" and depth == 0:
                    cur_rel = [rel, lineno, None, None]
                    sym.relationships.append(cur_rel)  # type: ignore[arg-type]
                elif kw == "annotation" and expr_rest is not None and \
                        name == NEEDS_REVIEW_ANNOTATION and cur_table is not None:
                    owner = next((s for s in reversed(stack) if s[1] == "measure"), None)
                    sym.warnings.append(Issue(
                        "warning", rel, f"line {lineno}: measure {owner[2] if owner else '?'!r} "
                                        "is marked needs-review; verify the DAX"))
            else:
                # property: name, name: value, name = expression
                if depth == 0:
                    raise _Err(f"unknown keyword {kw!r}")
                r = rest.strip()
                if not r:
                    pass
                elif r[0] == ":":
                    node_kind = "<valued>"
                    value = r[1:].strip()
                    _check_value(value)
                    if kw in ("fromColumn", "toColumn") and cur_rel is not None:
                        parts = _read_dotted(value)
                        if len(parts) != 2:
                            raise _Err(f"{kw} must be Table.Column")
                        cur_rel[2 if kw == "fromColumn" else 3] = tuple(parts)
                elif r[0] == "=":
                    expr_rest = r[1:].strip()
                else:
                    raise _Err(f"unknown keyword {kw!r}")
        except _Err as e:
            err(lineno, str(e))
            expr_rest = None
        stack.append((depth, node_kind, node_name))
        last_depth = depth
        # expression bodies
        if expr_rest is not None:
            if expr_rest.startswith("```"):
                closed = False
                while i < n:
                    cl = lines[i]
                    i += 1
                    if cl.strip() == "```":
                        closed = True
                        break
                if not closed:
                    err(lineno, "unclosed ``` expression fence")
            elif not expr_rest:
                seen = False
                # object bodies sit two tabs deeper (one-tab children are properties/annotations)
                prefix = "\t" * (depth + (2 if node_kind in _OBJECT_KEYWORDS else 1))
                while i < n and (not lines[i].strip() or lines[i].startswith(prefix)):
                    seen = seen or bool(lines[i].strip())
                    i += 1
                if not seen:
                    err(lineno, f"{node_kind if node_kind != '<property>' else kw} "
                                f"{node_name!r} has an empty expression")
    return issues


# ---------------------------------------------------------------- the validator
class _Run:
    def __init__(self, pbip: Path) -> None:
        self.pbip = pbip
        self.root = Path(os.path.abspath(pbip.parent))
        self.root_real = Path(os.path.realpath(self.root))
        self.issues: list[Issue] = []
        self.docs: dict[Path, Any] = {}
        self.sym = _Symbols({}, [], [], [])
        self.report_files: list[Path] = []

    def rel(self, p: Path) -> str:
        return Path(os.path.relpath(p, self.root)).as_posix()

    def err_text(self, e: Any) -> str:
        """Exception text for an issue: PBIP folder prefix removed, then shortened."""
        return _short(_strip_roots(str(e), (self.root_real, self.root)))

    def add(self, sev: Literal["error", "warning"], p: Path | str, msg: str) -> None:
        self.issues.append(Issue(sev, p if isinstance(p, str) else self.rel(p),
                                 _strip_roots(msg, (self.root_real, self.root))))

    # -- confinement: nothing outside the .pbip's parent directory is ever read
    def inside(self, p: Path) -> bool:
        return Path(os.path.realpath(p)).is_relative_to(self.root_real)

    def readable(self, p: Path) -> bool:
        """True if ``p`` may be read; otherwise an error Issue has been added."""
        try:
            if not self.inside(p):
                self.add("error", p, "path escapes the PBIP root (symlink or reference outside "
                                     "the project folder); not read")
                return False
            if p.stat().st_size > MAX_FILE_BYTES:
                self.add("error", p, f"file too large (over {MAX_FILE_BYTES // (1024 * 1024)} MB); "
                                     "not read")
                return False
        except FileNotFoundError:
            self.add("error", p, "file is missing")
            return False
        except OSError as e:
            self.add("error", p, f"cannot read file: {self.err_text(e)}")
            return False
        return True

    def read_text(self, p: Path) -> str | None:
        if not self.readable(p):
            return None
        try:
            return p.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            self.add("error", p, "file is not valid UTF-8")
        except OSError as e:
            self.add("error", p, f"cannot read file: {self.err_text(e)}")
        return None

    def load_json(self, p: Path) -> Any | None:
        if p in self.docs:
            return self.docs[p]
        doc = None
        text = self.read_text(p)
        if text is not None:
            try:
                doc = json.loads(text)
            except (json.JSONDecodeError, RecursionError) as e:
                self.add("error", p, f"invalid JSON: {self.err_text(e)}")
        self.docs[p] = doc
        return doc

    def walk(self, d: Path) -> list[Path]:
        """Files under ``d`` (directories are not followed through symlinks), capped."""
        out: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(d, followlinks=False):
            dirnames.sort()
            for name in sorted(filenames):
                out.append(Path(dirpath) / name)
                if len(out) > MAX_FILES:
                    self.add("error", d, f"too many files (over {MAX_FILES}); validation aborted")
                    return out[:MAX_FILES]
        return out

    def subdirs(self, d: Path) -> list[Path]:
        out = []
        try:
            entries = sorted(d.iterdir())
        except OSError:
            return out
        for e in entries:
            if e.is_dir():
                if e.is_symlink() and not self.inside(e):
                    self.add("error", e, "path escapes the PBIP root (symlinked folder); not read")
                    continue
                out.append(e)
        return out

    def resolve_ref(self, base: Path, ref: str, owner: Path, what: str) -> Path | None:
        target = Path(os.path.normpath(base / ref))
        if not self.inside(target):
            self.add("error", owner, f"{what} {_short(ref, 80)!r}: path escapes the PBIP root; not read")
            return None
        return target

    # -- structure
    def run(self) -> None:
        pbip = self.pbip
        if not pbip.is_file():
            self.add("error", pbip.name, "PBIP file not found or not a file")
            return
        doc = self.load_json(pbip)
        report_dir = model_dir = None
        if isinstance(doc, dict):
            arts = doc.get("artifacts")
            rp = None
            if isinstance(arts, list):
                for a in arts:
                    r = a.get("report") if isinstance(a, dict) else None
                    if isinstance(r, dict) and isinstance(r.get("path"), str):
                        rp = r["path"]
                        break
            if rp is None:
                self.add("error", pbip, "no artifacts[].report.path reference")
            else:
                report_dir = self.resolve_ref(self.root, rp, pbip, "report path")
                if report_dir is not None and not report_dir.is_dir():
                    self.add("error", pbip, f"referenced report folder {rp!r} does not exist")
                    report_dir = None
        elif doc is not None:
            self.add("error", pbip, "PBIP root must be a JSON object")
        if report_dir is not None:
            model_dir = self.find_model(report_dir)
        files = [pbip]
        for d in (report_dir, model_dir):
            if d is not None:
                found = [p for p in self.walk(d)
                         if p.suffix in _JSON_SUFFIXES or p.name == ".platform"]
                if d is report_dir:
                    self.report_files = [p for p in found if p.suffix == ".json"]
                files += found
        for p in files:
            self.schema_check(p)
        if model_dir is not None:
            self.check_model(model_dir)
        if report_dir is not None:
            self.check_report(report_dir)
        self.check_relationships()

    def find_model(self, report_dir: Path) -> Path | None:
        pbir = report_dir / "definition.pbir"
        doc = self.load_json(pbir)
        if not isinstance(doc, dict):
            return None
        ref = doc.get("datasetReference")
        by_path = ref.get("byPath") if isinstance(ref, dict) else None
        path = by_path.get("path") if isinstance(by_path, dict) else None
        if not isinstance(path, str):
            return None  # byConnection or missing: nothing to resolve (schema check reports it)
        model = self.resolve_ref(report_dir, path, pbir, "datasetReference byPath")
        if model is None:
            return None
        if not model.is_dir():
            self.add("error", pbir, f"datasetReference byPath {path!r} does not resolve to a folder")
            return None
        if not (model / "definition.pbism").is_file():
            self.add("error", model / "definition.pbism", "file is missing")
        return model

    def schema_check(self, p: Path) -> None:
        doc = self.load_json(p)
        required = p.name in _SCHEMA_REQUIRED_NAMES or p.suffix == ".pbip"
        if not isinstance(doc, dict):
            if doc is not None and required:
                self.add("error", p, "root must be a JSON object")
            return
        if "$schema" not in doc:
            if required:
                self.add("error", p, "missing $schema")
            return
        url = doc["$schema"]
        if not isinstance(url, str):
            self.add("error", p, "$schema must be a string")
            return
        try:
            v = _validator(url)
        except Exception as e:  # corrupt vendored schema must not crash validation
            self.add("warning", p, f"schema could not be loaded: {self.err_text(e)}")
            return
        if v is None:
            sev = "error" if url.startswith("https://developer.microsoft.com/") else "warning"
            self.add(sev, p, f"$schema {_short(url, 80)!r} is not a vendored schema version; "
                             "not validated")
            return
        try:
            errs = sorted(v.iter_errors(doc), key=lambda e: (list(map(str, e.absolute_path)), e.message))
        except Exception as e:
            self.add("error", p, f"schema validation failed: {self.err_text(e)}")
            return
        for e in errs[:_MAX_SCHEMA_ERRORS]:
            loc = "/".join(str(x) for x in e.absolute_path) or "(root)"
            self.add("error", p, f"schema violation at {loc}: {_short(e.message)}")
        if len(errs) > _MAX_SCHEMA_ERRORS:
            self.add("error", p, f"{len(errs) - _MAX_SCHEMA_ERRORS} more schema violations")

    # -- TMDL
    def check_model(self, model_dir: Path) -> None:
        definition = model_dir / "definition"
        if not (definition / "model.tmdl").is_file():
            self.add("error", definition / "model.tmdl", "file is missing")
        for p in sorted(q for q in self.walk(model_dir) if q.suffix == ".tmdl"):
            text = self.read_text(p)
            if text is None:
                continue
            self.issues += _parse_tmdl(text, self.rel(p), self.sym)
        self.issues += self.sym.warnings
        for t in self.sym.tables.values():
            if not t["columns"]:
                self.add("warning", t["file"], f"table {t['name']!r} has no columns")
        for rel, line, name in self.sym.refs:
            if name.casefold() not in self.sym.tables:
                self.add("error", rel, f"line {line}: ref table {name!r} has no table definition")

    def check_relationships(self) -> None:
        seen: dict[tuple, tuple[str, int]] = {}
        for rel, line, frm, to in self.sym.relationships:
            for side, ref in (("fromColumn", frm), ("toColumn", to)):
                if ref is None:
                    self.add("error", rel, f"line {line}: relationship is missing {side}")
                    continue
                t = self.sym.tables.get(ref[0].casefold())
                if t is None:
                    self.add("error", rel, f"line {line}: {side} references missing table {ref[0]!r}")
                elif ref[1].casefold() not in t["columns"]:
                    self.add("error", rel, f"line {line}: {side} references missing column "
                                           f"{ref[0]!r}[{ref[1]!r}]")
            if frm and to:
                key = tuple(x.casefold() for x in (*frm, *to))
                if key in seen:
                    self.add("error", rel, f"line {line}: duplicate relationship {frm[0]!r}[{frm[1]!r}]"
                                           f" -> {to[0]!r}[{to[1]!r}] (also at {seen[key][0]} "
                                           f"line {seen[key][1]})")
                else:
                    seen[key] = (rel, line)

    # -- report
    def check_report(self, report_dir: Path) -> None:
        pages_dir = report_dir / "definition" / "pages"
        pages_json = pages_dir / "pages.json"
        if pages_json.is_file():
            pj = self.load_json(pages_json)
            order = pj.get("pageOrder") if isinstance(pj, dict) else None
            if isinstance(order, list):
                for name in order:
                    if isinstance(name, str) and not (pages_dir / name).is_dir():
                        self.add("error", pages_json, f"pageOrder entry {name!r} has no page folder")
        if pages_dir.is_dir():
            for page in self.subdirs(pages_dir):
                vdir = page / "visuals"
                visuals = [v / "visual.json" for v in self.subdirs(vdir)
                           if (v / "visual.json").exists() or (v / "visual.json").is_symlink()] \
                    if vdir.is_dir() else []
                if not visuals:
                    label = page.name
                    pj = page / "page.json"
                    pdoc = self.load_json(pj) if pj.is_file() else None
                    if isinstance(pdoc, dict) and isinstance(pdoc.get("displayName"), str):
                        label = pdoc["displayName"]
                    self.add("warning", pj, f"page {label!r} has no visuals")
                names: dict[str, Path] = {}
                for v in visuals:
                    d = self.load_json(v)
                    if isinstance(d, dict) and isinstance(d.get("name"), str):
                        nm = d["name"]
                        if nm in names:
                            self.add("error", v, f"duplicate visual name {nm!r} on page "
                                                 f"{page.name!r} (also {self.rel(names[nm])})")
                        else:
                            names[nm] = v
                    self.check_placeholder(v)
        for p in self.report_files:
            doc = self.docs.get(p)
            if doc is not None:
                self.check_bindings(p, doc)

    def check_placeholder(self, path: Path) -> None:
        doc = self.load_json(path)
        anns = doc.get("annotations") if isinstance(doc, dict) else None
        if isinstance(anns, list):
            for a in anns:
                if isinstance(a, dict) and a.get("name") == PLACEHOLDER_ANNOTATION:
                    self.add("warning", path, "placeholder visual "
                             f"({_short(a.get('value', ''), 60)}) needs manual build")

    def check_bindings(self, path: Path, doc: Any) -> None:
        seen: set[tuple[str, str, str]] = set()
        for kind, entity, prop, where in _iter_fields(doc, ""):
            if (kind, entity, prop) in seen:
                continue
            seen.add((kind, entity, prop))
            t = self.sym.tables.get(entity.casefold())
            if t is None:
                self.add("error", path, f"binding at {where} references missing table {entity!r} "
                                        f"({kind.lower()} {prop!r})")
                continue
            if t["name"] != entity:
                self.add("warning", path, f"binding at {where}: table name differs only in case: "
                                          f"{entity!r} vs {t['name']!r}")
            key = prop.casefold()
            pools = {"Column": ("columns", "measures"), "Measure": ("measures", "columns"),
                     "Hierarchy": ("hier", None)}[kind]
            mine = t[pools[0]]
            if key in mine:
                if mine[key] != prop:
                    self.add("warning", path, f"binding at {where}: {kind.lower()} name differs "
                                              f"only in case: {prop!r} vs {mine[key]!r}")
                continue
            other = t[pools[1]] if pools[1] else {}
            hint = f" (it is a {'measure' if kind == 'Column' else 'column'})" if key in other else ""
            # auto date hierarchies are not in TMDL, so a missing hierarchy is only a warning
            self.add("warning" if kind == "Hierarchy" else "error", path,
                     f"binding at {where} references missing {kind.lower()} {entity!r}[{prop!r}]{hint}")


def _source_entity(expr: Any) -> str | None:
    src = expr.get("SourceRef") if isinstance(expr, dict) else None
    ent = src.get("Entity") if isinstance(src, dict) else None
    return ent if isinstance(ent, str) else None


def _iter_fields(node: Any, where: str, depth: int = 0) -> Iterable[tuple[str, str, str, str]]:
    """Yield (Column|Measure|Hierarchy, entity, property, pointer) for every field node."""
    if depth > 80:
        return
    if isinstance(node, dict):
        for kind in ("Column", "Measure", "Hierarchy"):
            ref = node.get(kind)
            if isinstance(ref, dict):
                ent = _source_entity(ref.get("Expression"))
                prop = ref.get("Hierarchy" if kind == "Hierarchy" else "Property")
                if ent is not None and isinstance(prop, str):
                    yield kind, ent, prop, f"{where}/{kind}" if where else kind
        for k, v in node.items():
            yield from _iter_fields(v, f"{where}/{k}", depth + 1)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _iter_fields(v, f"{where}/{i}", depth + 1)


def _strip_roots(msg: str, roots: Iterable[Path]) -> str:
    """Issue messages never hold absolute paths: the PBIP folder prefix is removed (paths
    become relative to it) from exception texts such as ``OSError`` messages."""
    for root in sorted({str(r) for r in roots}, key=len, reverse=True):
        msg = msg.replace(root + os.sep, "").replace(root + "/", "").replace(root, ".")
    return msg


def validate_pbip(pbip_path: Path) -> list[Issue]:
    """Validate the PBIP at ``pbip_path``; returns issues sorted by (path, message).
    Issue paths are relative to the PBIP folder (never absolute)."""
    pbip_path = Path(pbip_path)
    try:
        run = _Run(pbip_path)
    except Exception as e:  # pragma: no cover - defensive
        parent = pbip_path.parent
        roots = (parent, Path(os.path.abspath(parent)), Path(os.path.realpath(parent)))
        return [Issue("error", pbip_path.name,
                      f"cannot validate: {_short(_strip_roots(str(e), roots))}")]
    try:
        run.run()
    except Exception as e:  # never crash on malformed input
        run.add("error", run.pbip.name, f"validator internal error: {type(e).__name__}: {run.err_text(e)}")
    return sorted(set(run.issues), key=lambda i: (i.path, i.message, i.severity))
