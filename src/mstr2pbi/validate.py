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
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Literal

SCHEMA_ROOT = Path(__file__).resolve().parent / "schemas"
SCHEMA_BASE = "https://developer.microsoft.com/json-schemas/"
PLACEHOLDER_ANNOTATION = "MSTR2PBI_Placeholder"
NEEDS_REVIEW_ANNOTATION = "MSTR2PBI_NeedsReview"
_JSON_SUFFIXES = {".json", ".pbir", ".pbism", ".pbip"}
_MAX_SCHEMA_ERRORS = 10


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
                elif kw in ("database", "model", "createOrReplace", "linguisticMetadata",
                            "refreshPolicy") and (not r or r[0] in "=:"):
                    name, after = kw, r
                elif not r:
                    if kw in ("database", "model", "linguisticMetadata", "refreshPolicy"):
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
                    sym.tables.setdefault(name.casefold(), cur_table)
                elif kw == "column" and cur_table is not None:
                    cur_table["columns"][name.casefold()] = name
                elif kw == "measure" and cur_table is not None:
                    cur_table["measures"][name.casefold()] = name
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
                prefix = "\t" * (depth + 1)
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
        self.root = pbip.parent
        self.issues: list[Issue] = []
        self.docs: dict[Path, Any] = {}
        self.sym = _Symbols({}, [], [], [])

    def rel(self, p: Path) -> str:
        return Path(os.path.relpath(p, self.root)).as_posix()

    def add(self, sev: Literal["error", "warning"], p: Path | str, msg: str) -> None:
        self.issues.append(Issue(sev, p if isinstance(p, str) else self.rel(p), msg))

    def load_json(self, p: Path) -> Any | None:
        if p in self.docs:
            return self.docs[p]
        doc = None
        try:
            doc = json.loads(p.read_bytes().decode("utf-8-sig"))
        except FileNotFoundError:
            self.add("error", p, "file is missing")
        except UnicodeDecodeError:
            self.add("error", p, "file is not valid UTF-8")
        except (json.JSONDecodeError, RecursionError) as e:
            self.add("error", p, f"invalid JSON: {_short(e)}")
        except OSError as e:
            self.add("error", p, f"cannot read file: {_short(e)}")
        self.docs[p] = doc
        return doc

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
                report_dir = self.root / rp
                if not report_dir.is_dir():
                    self.add("error", pbip, f"referenced report folder {rp!r} does not exist")
                    report_dir = None
        elif doc is not None:
            self.add("error", pbip, "PBIP root must be a JSON object")
        if report_dir is not None:
            model_dir = self.find_model(report_dir)
        dirs = [d for d in (report_dir, model_dir) if d is not None]
        files = [pbip]
        for d in dirs:
            files += sorted(p for p in d.rglob("*") if p.is_file() and not p.is_symlink()
                            and (p.suffix in _JSON_SUFFIXES or p.name == ".platform"))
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
        model = Path(os.path.normpath(report_dir / path))
        if not model.is_dir():
            self.add("error", pbir, f"datasetReference byPath {path!r} does not resolve to a folder")
            return None
        if not (model / "definition.pbism").is_file():
            self.add("error", model / "definition.pbism", "file is missing")
        return model

    def schema_check(self, p: Path) -> None:
        doc = self.load_json(p)
        if not isinstance(doc, dict) or "$schema" not in doc:
            return
        url = doc["$schema"]
        try:
            v = _validator(url) if isinstance(url, str) else None
        except Exception as e:  # corrupt vendored schema must not crash validation
            self.add("warning", p, f"schema could not be loaded: {_short(e)}")
            return
        if v is None:
            self.add("warning", p, f"$schema {_short(url, 80)!r} is not a vendored schema; not validated")
            return
        try:
            errs = sorted(v.iter_errors(doc), key=lambda e: (list(map(str, e.absolute_path)), e.message))
        except Exception as e:
            self.add("error", p, f"schema validation failed: {_short(e)}")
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
        for p in sorted(model_dir.rglob("*.tmdl")):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                text = p.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                self.add("error", p, "file is not valid UTF-8")
                continue
            except OSError as e:
                self.add("error", p, f"cannot read file: {_short(e)}")
                continue
            self.issues += _parse_tmdl(text.lstrip("﻿"), self.rel(p), self.sym)
        self.issues += self.sym.warnings
        for t in self.sym.tables.values():
            if not t["columns"]:
                self.add("warning", t["file"], f"table {t['name']!r} has no columns")
        for rel, line, name in self.sym.refs:
            if name.casefold() not in self.sym.tables:
                self.add("error", rel, f"line {line}: ref table {name!r} has no table definition")

    def check_relationships(self) -> None:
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
        if not pages_dir.is_dir():
            return
        for page in sorted(d for d in pages_dir.iterdir() if d.is_dir()):
            visuals = sorted((page / "visuals").glob("*/visual.json")) \
                if (page / "visuals").is_dir() else []
            if not visuals:
                label = page.name
                pdoc = self.load_json(page / "page.json") if (page / "page.json").is_file() else None
                if isinstance(pdoc, dict) and isinstance(pdoc.get("displayName"), str):
                    label = pdoc["displayName"]
                self.add("warning", page / "page.json", f"page {label!r} has no visuals")
            for v in visuals:
                self.check_visual(v)

    def check_visual(self, path: Path) -> None:
        doc = self.load_json(path)
        if not isinstance(doc, dict):
            return
        anns = doc.get("annotations")
        if isinstance(anns, list):
            for a in anns:
                if isinstance(a, dict) and a.get("name") == PLACEHOLDER_ANNOTATION:
                    self.add("warning", path, "placeholder visual "
                             f"({_short(a.get('value', ''), 60)}) needs manual build")
        query = doc.get("visual", {}).get("query") if isinstance(doc.get("visual"), dict) else None
        if query is None:
            return
        seen: set[tuple[str, str, str]] = set()
        for kind, entity, prop in _iter_fields(query):
            if (kind, entity, prop) in seen:
                continue
            seen.add((kind, entity, prop))
            t = self.sym.tables.get(entity.casefold())
            if t is None:
                self.add("error", path, f"binding references missing table {entity!r} "
                                        f"({kind.lower()} {prop!r})")
                continue
            mine, other = (t["columns"], t["measures"]) if kind == "Column" \
                else (t["measures"], t["columns"])
            if prop.casefold() in mine:
                continue
            hint = f" (it is a {'measure' if kind == 'Column' else 'column'})" \
                if prop.casefold() in other else ""
            self.add("error", path, f"binding references missing {kind.lower()} "
                                    f"{entity!r}[{prop!r}]{hint}")


def _iter_fields(node: Any, depth: int = 0) -> Iterable[tuple[str, str, str]]:
    """Yield (Column|Measure, entity, property) for every field reference under ``node``."""
    if depth > 60:
        return
    if isinstance(node, dict):
        for kind in ("Column", "Measure"):
            ref = node.get(kind)
            if isinstance(ref, dict):
                expr = ref.get("Expression")
                src = expr.get("SourceRef") if isinstance(expr, dict) else None
                ent = src.get("Entity") if isinstance(src, dict) else None
                prop = ref.get("Property")
                if isinstance(ent, str) and isinstance(prop, str):
                    yield kind, ent, prop
        for v in node.values():
            yield from _iter_fields(v, depth + 1)
    elif isinstance(node, list):
        for v in node:
            yield from _iter_fields(v, depth + 1)


def validate_pbip(pbip_path: Path) -> list[Issue]:
    """Validate the PBIP at ``pbip_path``; returns issues sorted by (path, message)."""
    try:
        run = _Run(Path(pbip_path))
    except Exception as e:  # pragma: no cover - defensive
        return [Issue("error", str(pbip_path), f"cannot validate: {_short(e)}")]
    try:
        run.run()
    except Exception as e:  # never crash on malformed input
        run.add("error", run.pbip.name, f"validator internal error: {type(e).__name__}: {_short(e)}")
    return sorted(set(run.issues), key=lambda i: (i.path, i.message, i.severity))
