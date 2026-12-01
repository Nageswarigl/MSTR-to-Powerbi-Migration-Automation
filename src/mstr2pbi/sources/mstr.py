"""MicroStrategy (11.3.x) REST client and dossier normalizer. Read-only.

Endpoints and response shapes are documented in ``docs/mstr-api-findings.md``.

``MstrClient.get_dossier_definition`` returns a *bundle* dict::

    {"definition":     GET /v2/dossiers/{id}/definition (as returned),
     "instance":       {"datasets": {...}, "layouts": [...]}  # trimmed instance payload
     "visualizations": {vizKey: trimmed visualization definition (no data)},
     "prompts":        GET /documents/{id}/prompts,
     "errors":         [str, ...],                      # non-fatal fetch problems
     "visualization_errors": {vizKey: str}}             # per-visualisation fetch failures

Transient failures of idempotent GETs (HTTP 429/502/503/504, timeouts, connection
errors) are retried up to ``MAX_RETRIES`` times with exponential backoff (1, 2, 4 s),
honouring a numeric ``Retry-After`` capped at ``MAX_RETRY_WAIT`` seconds. POSTs (login,
instance creation) are never retried: creating an instance is not idempotent. A
visualisation whose definition still cannot be fetched is recorded in ``errors`` and
``visualization_errors`` and normalised with ``raw.fetch_error`` (REPORT.md flags it), so
it is never silently treated as a visual without bindings.

``normalize_dossier`` turns a bundle (or a bare v2 definition) into ``models.Dossier``.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any, Iterator
from urllib.parse import urlparse

import requests

from mstr2pbi.config import MstrSettings
from mstr2pbi.models import Box, DatasetRef, Dossier, FieldRef, FilterDef, Page, PromptDef, Visual

DOSSIER_TYPE = 55
DOSSIER_SUBTYPE = 14081
SEARCH_EXACT = 2  # searches/results pattern: exact, case-insensitive (verified on 11.3.1260)
OBJECT_TYPES = {
    "filter": 1, "report": 3, "dataset": 3, "cube": 3, "metric": 4, "prompt": 10,
    "attribute": 12, "dossier": 55, "document": 55,
}
_ID_RE = re.compile(r"^[0-9A-Fa-f]{32}$")
TIMEOUT = 120
MAX_RETRIES = 3            # retries after the first attempt (idempotent GETs only)
RETRY_BACKOFF = 1.0        # seconds; doubled per retry
MAX_RETRY_WAIT = 30.0      # cap for Retry-After and backoff
RETRY_STATUSES = frozenset({429, 502, 503, 504})


class MstrError(RuntimeError):
    """Any MSTR client failure. Messages never contain credentials or tokens."""


class MstrHttpError(MstrError):
    def __init__(self, method: str, path: str, status: int, detail: str):
        self.status = status
        super().__init__(f"MSTR {method} {path} failed (HTTP {status}){': ' + detail if detail else ''}")


class DossierNotFoundError(MstrError):
    pass


class AmbiguousDossierError(MstrError):
    def __init__(self, name: str, candidates: list[tuple[str, str]]):
        self.candidates = candidates
        listing = "; ".join(f"{i} ({n})" for i, n in candidates)
        super().__init__(
            f"Dossier name {name!r} matches {len(candidates)} dossiers; pass an ID instead: {listing}")


def api_base_url(url: str) -> str:
    """REST base from the configured MSTR URL: keep an explicit ``.../api``, otherwise
    ``<scheme>://<host>/<Library app>/api`` (``/Library`` when the URL points elsewhere,
    e.g. at the Web servlet)."""
    p = urlparse(url)
    root = f"{p.scheme}://{p.netloc}"
    path = p.path.rstrip("/")
    m = re.search(r"/api(?=/|$)", path)
    if m:
        return root + path[: m.end()]
    segs = [s for s in path.split("/") if s]
    if len(segs) == 1 and "library" in segs[0].lower():
        return f"{root}/{segs[0]}/api"
    return f"{root}/Library/api"


def _error_detail(resp: requests.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        if isinstance(body.get("errors"), list) and body["errors"]:
            e = body["errors"][0]
            return f"{e.get('code', '')} {e.get('message', '')}".strip()
        return f"{body.get('code', '')} {body.get('message', '')}".strip()
    return ""


class MstrClient:
    def __init__(self, settings: MstrSettings, session: requests.Session | None = None,
                 sleep: Callable[[float], Any] = time.sleep):
        self.settings = settings
        self.base = api_base_url(settings.url)
        self.session = session or requests.Session()
        self._token: str | None = None
        self._sleep = sleep

    # ---------- auth / transport ----------
    def login(self) -> None:
        resp = self.session.post(
            f"{self.base}/auth/login",
            json={"username": self.settings.username,
                  "password": self.settings.password.get_secret_value(),
                  "loginMode": self.settings.login_mode},
            timeout=TIMEOUT,
        )
        if resp.status_code not in (200, 204):
            raise MstrError(f"MSTR login failed (HTTP {resp.status_code}): {_error_detail(resp)}")
        token = resp.headers.get("X-MSTR-AuthToken")
        if not token:
            raise MstrError("MSTR login response had no X-MSTR-AuthToken header")
        self._token = token
        self.session.headers["X-MSTR-AuthToken"] = token

    def logout(self) -> None:
        if self._token:
            try:
                self.session.post(f"{self.base}/auth/logout", timeout=30)
            finally:
                self._token = None
                self.session.headers.pop("X-MSTR-AuthToken", None)

    def _project(self) -> str:
        if not self.settings.project_id:
            raise MstrError("MSTR project_id is not configured (set mstr.project_id in config.yaml)")
        return self.settings.project_id

    def _request(self, method: str, path: str, *, retry_auth: bool = True, **kw) -> Any:
        project = self._project()
        if not self._token:
            self.login()
        headers = {"X-MSTR-ProjectID": project}
        retries = MAX_RETRIES if method.upper() == "GET" else 0
        attempt = 0
        while True:
            try:
                resp = self.session.request(method, f"{self.base}{path}", headers=headers,
                                            timeout=TIMEOUT, **kw)
            except (requests.Timeout, requests.ConnectionError):
                if attempt >= retries:
                    raise
                self._sleep(_retry_wait(None, attempt))
                attempt += 1
                continue
            if resp.status_code in RETRY_STATUSES and attempt < retries:
                self._sleep(_retry_wait(resp, attempt))
                attempt += 1
                continue
            break
        if resp.status_code == 401 and retry_auth:  # session expired: log in again once
            self._token = None
            return self._request(method, path, retry_auth=False, **kw)
        if resp.status_code >= 400:
            raise MstrHttpError(method, path, resp.status_code, _error_detail(resp))
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    def _get(self, path: str, **params) -> Any:
        return self._request("GET", path, params=params or None)

    # ---------- lookups ----------
    def get_object(self, type: str, id: str) -> dict:  # noqa: A002 (interface name)
        t = OBJECT_TYPES.get(str(type).lower(), type)
        return self._get(f"/objects/{id}", type=int(t))

    def find_dossier(self, id_or_name: str) -> str:
        """Return the dossier ID for an ID or an exact (case-insensitive) name. Leading
        and trailing whitespace (incl. newlines from copy/paste) is ignored."""
        id_or_name = id_or_name.strip()
        if _ID_RE.match(id_or_name):
            dossier_id = id_or_name.upper()
            try:
                self.get_object("dossier", dossier_id)
            except MstrHttpError as exc:
                if exc.status == 404:
                    raise DossierNotFoundError(f"No dossier with ID {dossier_id}") from None
                raise
            return dossier_id
        res = self._get("/searches/results", name=id_or_name, pattern=SEARCH_EXACT,
                        type=DOSSIER_TYPE, limit=200)
        want = id_or_name.casefold()
        cands = [(r["id"], r["name"]) for r in (res or {}).get("result", [])
                 if r.get("subtype", DOSSIER_SUBTYPE) == DOSSIER_SUBTYPE
                 and r.get("name", "").casefold() == want]
        if not cands:
            raise DossierNotFoundError(f"No dossier named {id_or_name!r} in the project")
        if len(cands) > 1:
            raise AmbiguousDossierError(id_or_name, cands)
        return cands[0][0]

    def _create_instance(self, dossier_id: str) -> str:
        return self._request("POST", f"/dossiers/{dossier_id}/instances", json={})["mid"]

    # ---------- definition ----------
    def get_dossier_definition(self, dossier_id: str) -> dict:
        definition = self._get(f"/v2/dossiers/{dossier_id}/definition")
        iid = self._create_instance(dossier_id)
        errors: list[str] = []
        viz_errors: dict[str, str] = {}
        instance = _trim_instance(self._get(f"/dossiers/{dossier_id}/instances/{iid}"))
        visualizations: dict[str, dict] = {}
        for chapter in definition.get("chapters", []):
            for page in chapter.get("pages", []):
                for viz, _stack in _page_visualizations(page):
                    path = (f"/v2/dossiers/{dossier_id}/instances/{iid}/chapters/"
                            f"{chapter['key']}/visualizations/{viz['key']}")
                    try:
                        visualizations[viz["key"]] = _trim_viz(self._get(path, limit=1))
                    except (MstrHttpError, requests.RequestException) as exc:
                        msg = (str(exc) if isinstance(exc, MstrHttpError) else
                               f"MSTR GET {path} failed after {MAX_RETRIES + 1} attempts "
                               f"({type(exc).__name__})")
                        errors.append(f"visualization {viz['key']}: {msg}")
                        viz_errors[viz["key"]] = msg
        try:
            prompts = self._get(f"/documents/{dossier_id}/prompts") or []
        except MstrHttpError as exc:
            prompts = []
            errors.append(f"prompts: {exc}")
        return {"definition": definition, "instance": instance,
                "visualizations": visualizations, "prompts": prompts, "errors": errors,
                "visualization_errors": viz_errors}

    # ---------- lineage ----------
    def get_lineage(self, dossier_id: str) -> dict:
        """Physical lineage per dataset: SQL text plus MSTR object -> SQL column mapping."""
        iid = self._create_instance(dossier_id)
        sql_view = self._get(f"/dossiers/{dossier_id}/instances/{iid}/datasets/sqlView") or {}
        out = []
        for ds in sql_view.get("datasets", []):
            entry: dict[str, Any] = {"id": ds["id"], "name": ds.get("name"),
                                     "source_type": None, "sql": ds.get("sqlStatement"),
                                     "columns": [], "attributes": [], "metrics": []}
            try:
                model = self._get(f"/model/reports/{ds['id']}")
            except MstrHttpError as exc:
                entry["error"] = str(exc)
            else:
                entry.update(_lineage_from_model(model))
                entry["sql"] = entry["sql"] or _model_sql(model)
            out.append(entry)
        return {"datasets": out}


def _retry_wait(resp: requests.Response | None, attempt: int) -> float:
    """Seconds to wait before retry ``attempt + 1``: a numeric ``Retry-After`` if the
    server sent one, else exponential backoff; capped at ``MAX_RETRY_WAIT``."""
    raw = resp.headers.get("Retry-After") if resp is not None else None
    try:
        wait = float(raw) if raw is not None else None
    except ValueError:
        wait = None
    if wait is None or wait < 0:
        wait = RETRY_BACKOFF * 2 ** attempt
    wait = min(wait, MAX_RETRY_WAIT)
    return int(wait) if wait == int(wait) else wait


# ---------- trimming helpers (drop data values and formatting) ----------
_FMT_KEYS = ("top", "left", "width", "height")


def _trim_instance(inst: dict) -> dict:
    datasets = {}
    for ds_id, ds in (inst.get("datasets") or {}).items():
        datasets[ds_id] = {
            "name": ds.get("name"), "type": ds.get("type"), "st": ds.get("st"),
            "att": [{"t": a.get("t"), "n": a.get("n"), "did": a.get("did"),
                     "fs": [{"fid": f.get("fid"), "fnm": f.get("fnm")} for f in a.get("fs", [])]}
                    for a in ds.get("att", [])],
            "mx": [{k: m[k] for k in ("t", "n", "did", "dt", "um", "isSmart", "f") if k in m}
                   for m in ds.get("mx", [])],
        }
    layouts = []
    for lay in (inst.get("defn") or {}).get("layouts", []):
        units = {}
        for key, u in (lay.get("units") or {}).items():
            unit = {k: u[k] for k in ("pnk", "t", "n", "ttl") if k in u}
            fmts = {k: u["fmts"][k] for k in _FMT_KEYS if k in (u.get("fmts") or {})}
            if fmts:
                unit["fmts"] = fmts
            if (u.get("vis") or {}).get("vn"):
                unit["vis"] = {"vn": u["vis"]["vn"]}
            units[key] = unit
        layouts.append({"k": lay.get("k"), "title": lay.get("title"),
                        "loaded": lay.get("loaded"), "units": units})
    return {"datasets": datasets, "layouts": layouts}


def _trim_viz(viz: dict) -> dict:
    out = {k: v for k, v in viz.items() if k not in ("data", "k", "n")}
    grid = ((out.get("definition") or {}).get("grid")) or {}
    for axis in ("rows", "columns"):
        units = []
        for u in grid.get(axis, []):
            u = dict(u)
            if u.get("type") == "templateMetrics":
                u["elements"] = [{k: v for k, v in e.items() if k not in ("min", "max")}
                                 for e in u.get("elements", [])]
            else:
                u.pop("elements", None)  # attribute element values are data
            units.append(u)
        if axis in grid:
            grid[axis] = units
    return out


def _model_sql(model: dict) -> str | None:
    tree = ((((model.get("dataSource") or {}).get("table") or {}).get("physicalTable") or {})
            .get("sqlExpression") or {}).get("tree") or {}
    parts = [c.get("variant", {}).get("value", "") for c in tree.get("children", [])
             if c.get("type") == "constant"]
    return "".join(parts) or None


def _column_of(expr: dict | None) -> str | None:
    tree = (expr or {}).get("tree") or {}
    return tree.get("name") if tree.get("type") == "column_reference" else None


def _lineage_from_model(model: dict) -> dict:
    table = (model.get("dataSource") or {}).get("table") or {}
    cols = [{"id": c.get("id"), "name": c.get("name"),
             "data_type": (c.get("dataType") or {}).get("type")}
            for c in (table.get("physicalTable") or {}).get("columns", [])]
    attrs = [{"id": a.get("id"), "name": a.get("name"),
              "forms": [{"id": f.get("id"), "name": f.get("name"),
                         "column": _column_of(f.get("expression"))} for f in a.get("forms", [])]}
             for a in table.get("attributes", [])]
    mets = [{"id": m.get("id"), "name": m.get("name"), "column": _column_of(m.get("expression"))}
            for m in table.get("metrics", [])]
    return {"source_type": model.get("sourceType"), "columns": cols,
            "attributes": attrs, "metrics": mets}


# ---------- normalizer ----------
def _page_visualizations(container: dict, stack: dict | None = None) -> Iterator[tuple[dict, dict | None]]:
    """Visualizations of a page/panel, then those inside (nested) panel stacks."""
    for v in container.get("visualizations", []) or []:
        yield v, stack
    for ps in container.get("panelStacks", []) or []:
        for panel in ps.get("panels", []) or []:
            info = {"key": ps.get("key"), "name": ps.get("name"),
                    "panel_key": panel.get("key"), "panel_name": panel.get("name"),
                    "current": panel.get("key") == ps.get("currentPanelKey")}
            yield from _page_visualizations(panel, info)


def _container_items(container: dict, key: str) -> Iterator[dict]:
    yield from container.get(key, []) or []
    for ps in container.get("panelStacks", []) or []:
        for panel in ps.get("panels", []) or []:
            yield from _container_items(panel, key)


def _px(v: Any) -> float | None:
    if isinstance(v, (int, float)):
        return float(v)
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*(px)?\s*", str(v))
    return float(m.group(1)) if m else None


def _position(unit: dict | None) -> Box | None:
    fmts = (unit or {}).get("fmts") or {}
    vals = {k: _px(fmts.get(k)) for k in _FMT_KEYS}
    if any(v is None for v in vals.values()):
        return None
    return Box(x=vals["left"], y=vals["top"], width=vals["width"], height=vals["height"])


def _target(source: dict | None, fallback_name: str) -> FieldRef | None:
    if not source or not source.get("id"):
        return None
    kind = "metric" if source.get("type") == 4 else "attribute"
    return FieldRef(mstr_id=source["id"], name=source.get("name") or fallback_name, kind=kind)


def _filter(sel: dict, scope: str, extra: dict | None = None) -> FilterDef:
    cur = sel.get("currentSelection") or {}
    if cur.get("allSelected"):
        op = "all"
    elif cur.get("selectionStatus") == "included":
        op = "in"
    elif cur.get("selectionStatus") == "excluded":
        op = "not_in"
    else:
        op = sel.get("selectorType")
    raw = {"scope": scope, "selector_type": sel.get("selectorType"),
           "display_style": sel.get("displayStyle"), "summary": sel.get("summary"),
           "targets": [t.get("key") for t in sel.get("targets", []) or []],
           "multi_select": sel.get("multiSelectionAllowed"), "has_all": sel.get("hasAllOption")}
    raw.update(extra or {})
    return FilterDef(key=sel["key"], name=sel.get("name", ""), target=_target(sel.get("source"), sel.get("name", "")),
                     operator=op, values=[str(e.get("name")) for e in cur.get("elements", []) or []],
                     raw={k: v for k, v in raw.items() if v is not None})


def _viz_filter(viz: dict) -> FilterDef:
    sel = viz["selector"]
    return FilterDef(
        key=sel.get("visualizationKey") or viz["key"], name=viz.get("name", ""), target=None,
        operator="visualization_as_filter",
        raw={"scope": "page", "selector_type": sel.get("selectorType"),
             "targets": [t.get("key") for t in sel.get("targets", []) or []],
             "expression": (sel.get("currentSelection") or {}).get("expression")})


class _Catalog:
    def __init__(self, instance: dict):
        self.formulas: dict[str, str] = {}
        self.derived: set[str] = set()
        for ds in (instance.get("datasets") or {}).values():
            for m in ds.get("mx", []):
                if m.get("um"):
                    self.derived.add(m["did"])
                if m.get("f"):
                    self.formulas[m["did"]] = m["f"]
        self.units: dict[str, dict] = {}
        for lay in instance.get("layouts", []):
            self.units.update(lay.get("units") or {})

    def metric(self, e: dict) -> FieldRef:
        kind = "derived_metric" if e.get("derived") or e["id"] in self.derived else "metric"
        return FieldRef(mstr_id=e["id"], name=e.get("name", ""), kind=kind,
                        formula=self.formulas.get(e["id"]))


def _bindings(grid: dict, cat: _Catalog, raw: dict) -> dict[str, list[FieldRef]]:
    out: dict[str, list[FieldRef]] = {"rows": [], "columns": [], "metrics": []}
    for axis in ("rows", "columns"):
        for u in grid.get(axis, []) or []:
            if u.get("type") == "templateMetrics":
                out["metrics"] += [cat.metric(e) for e in u.get("elements", [])]
                continue
            if u.get("type") != "attribute":
                raw.setdefault("non_attribute_units", []).append(
                    {"id": u.get("id"), "name": u.get("name"), "type": u.get("type")})
            forms = [f.get("name") for f in u.get("forms", []) or [] if f.get("name")]
            out[axis].append(FieldRef(mstr_id=u.get("id", ""), name=u.get("name", ""),
                                      kind="attribute", form=",".join(forms) or None))
    return out


def _visual(viz: dict, stack: dict | None, chapter_key: str, cat: _Catalog,
            vizdefs: dict, vizerrs: dict | None = None) -> Visual:
    vdef = vizdefs.get(viz["key"])
    unit = cat.units.get(viz["key"])
    mstr_type = (viz.get("visualizationType") or (vdef or {}).get("visualizationType")
                 or ((unit or {}).get("vis") or {}).get("vn") or "unknown")
    raw: dict[str, Any] = {"chapter_key": chapter_key, "binding_missing": vdef is None}
    if vdef is None and (vizerrs or {}).get(viz["key"]):
        raw["fetch_error"] = str(vizerrs[viz["key"]])
    if viz.get("selector"):
        raw["selector"] = viz["selector"]
    if stack:
        raw["panel_stack"] = stack
    grid = ((vdef or {}).get("definition") or {}).get("grid") or {}
    for src, dst in (("viewFilterSummary", "view_filter"), ("metricLimitSummary", "metric_limit")):
        if grid.get(src):
            raw[dst] = grid[src]
    b = _bindings(grid, cat, raw)
    return Visual(key=viz["key"], name=viz.get("name", ""), mstr_type=mstr_type,
                  rows=b["rows"], columns=b["columns"], metrics=b["metrics"],
                  position=_position(unit), raw=raw)


def _prompt(p: dict) -> PromptDef:
    default = None
    answers = p.get("defaultAnswers")
    if isinstance(answers, list) and answers:
        default = ", ".join(str(a.get("name", a.get("id")) if isinstance(a, dict) else a)
                            for a in answers)
    elif p.get("defaultAnswer") is not None:
        default = str(p["defaultAnswer"])
    return PromptDef(key=str(p.get("key") or p.get("id")), name=p.get("name") or p.get("title") or "",
                     kind=p.get("type"), default=default,
                     raw={k: v for k, v in p.items() if k in ("id", "title", "required", "source")})


def _dataset_kind(info: dict | None) -> str | None:
    if not info:
        return None
    if info.get("type") == 3:
        return "cube" if info.get("st") in (776, 779) else "report"
    return str(info.get("type"))


def normalize_dossier(raw: dict) -> Dossier:
    """Normalize a client bundle (or a bare v2 dossier definition) into ``Dossier``.

    Decisions: chapters are flattened into pages (``"<chapter> / <page>"`` names when
    the dossier has more than one chapter); chapter filter-panel filters are copied to
    every page of their chapter (``raw.scope == "chapter"``); page selectors and
    visualization-as-filter selectors become page filters; panel-stack visuals are
    included with ``raw.panel_stack``; text/shape/image fields become visuals with
    ``mstr_type == "field:<fieldType>"`` so nothing is silently dropped.
    """
    bundle = raw if "definition" in raw else {"definition": raw}
    d = bundle["definition"]
    instance = bundle.get("instance") or {}
    vizdefs = bundle.get("visualizations") or {}
    vizerrs = bundle.get("visualization_errors") or {}
    cat = _Catalog(instance)
    chapters = d.get("chapters", []) or []
    multi = len(chapters) > 1
    pages: list[Page] = []
    for ch in chapters:
        ch_filters = [_filter(f, "chapter", {"chapter_key": ch.get("key")})
                      for f in ch.get("filters", []) or []]
        for pg in ch.get("pages", []) or []:
            visuals, filters = [], list(ch_filters)
            for viz, stack in _page_visualizations(pg):
                visuals.append(_visual(viz, stack, ch.get("key", ""), cat, vizdefs, vizerrs))
                if viz.get("selector"):
                    filters.append(_viz_filter(viz))
            for fld in _container_items(pg, "fields"):
                visuals.append(Visual(key=fld["key"], name=fld.get("name", ""),
                                      mstr_type=f"field:{fld.get('fieldType', 'unknown')}",
                                      position=_position(cat.units.get(fld["key"])),
                                      raw={"chapter_key": ch.get("key"),
                                           "field_type": fld.get("fieldType")}))
            filters += [_filter(s, "page") for s in _container_items(pg, "selectors")]
            name = f"{ch.get('name', '')} / {pg.get('name', '')}" if multi else pg.get("name", "")
            pages.append(Page(key=pg["key"], name=name, visuals=visuals, filters=filters))
    inst_ds = instance.get("datasets") or {}
    datasets = [DatasetRef(id=ds["id"], name=ds.get("name", ""), kind=_dataset_kind(inst_ds.get(ds["id"])))
                for ds in d.get("datasets", []) or []]
    prompts = [_prompt(p) for p in bundle.get("prompts") or []]
    return Dossier(id=d["id"], name=d.get("name", ""), pages=pages, datasets=datasets,
                   filters=[], prompts=prompts)
