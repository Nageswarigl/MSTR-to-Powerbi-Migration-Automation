"""Compile a ReportSpec into a Power BI report in PBIR format (enhanced report format).

Output (``out_dir`` is the ``<name>.Report`` folder)::

    definition.pbir                                   definitionProperties 2.0.0, version "4.0",
                                                      datasetReference.byPath -> ../<model dir>
    definition/version.json                           versionMetadata 1.0.0, version "2.0.0"
    definition/report.json                            report 3.3.0 (base theme + settings)
    definition/pages/pages.json                       pagesMetadata 1.1.0 (pageOrder, activePageName)
    definition/pages/<page>/page.json                 page 2.1.0
    definition/pages/<page>/visuals/<v>/visual.json   visualContainer 2.9.0

Schema versions (vendored under ``mstr2pbi/schemas``, see its README): the newest version of
each PBIR schema released by May 2026, i.e. at least four monthly releases older than the
target Desktop 2.159 (Oct 2026, "26.10"). Desktop reads older PBIR versions and upgrades
them on save, so a margin is safer than the newest schema.

Folder names: pages and visuals use 20-hex ids from sha1 of the spec keys (the format
Desktop itself uses; names must be word characters or hyphens, max 50).

Visual kinds: ``VisualSpec.kind`` is normalised (lower-case, ``-``/space -> ``_``) and
looked up in ``VISUAL_KIND_MAP``. Kinds that are absent (maps, sankey, network, custom
visuals, anything unknown) and ``placeholder=True`` visuals become a text box that names
the original kind and says "needs manual build" (annotation ``MSTR2PBI_Placeholder``).

  =========================================  ======================  ==========================
  spec kind                                  visualType              data roles
  =========================================  ======================  ==========================
  table, grid, table_ex                      tableEx                 Values
  matrix, crosstab, pivot, heatmap,          pivotTable              Rows, Columns, Values
  heat_map
  bar, clustered_bar, horizontal_bar         clusteredBarChart       Category, Y, Series
  column, clustered_column, bar_chart,       clusteredColumnChart    Category, Y, Series
  vertical_bar  (MSTR bar_chart is vertical
  by default)
  stacked_bar                                barChart                Category, Y, Series
  stacked_column                             columnChart             Category, Y, Series
  line, line_chart                           lineChart               Category, Y, Series
  area, area_chart                           areaChart               Category, Y, Series
  stacked_area                               stackedAreaChart        Category, Y, Series
  pie, pie_chart                             pieChart                Category, Y, Series
  donut, ring, ring_chart                    donutChart              Category, Y, Series
  scatter, bubble, scatter_chart,            scatterChart            Category, Series, X, Y,
  bubble_chart                                                       Size
  card, kpi, comparison_kpi                  card                    Values
  multi_row_card, multi_kpi                  multiRowCard            Values
  gauge                                      gauge                   Y, MinValue, MaxValue,
                                                                     TargetValue
  slicer, selector, filter                   slicer                  Values
  treemap, tree_map                          treemap                 Group, Details, Values
  text, textbox, text_box                    textbox                 (none; shows the title)
  =========================================  ======================  ==========================

Role names: each spec role (lower-cased) is mapped per visual type via ``ROLE_MAP``
(e.g. category/axis/x/rows -> Category for charts, values/y/metrics -> Y). A role name the
visual type does not know is routed by reference type: column refs go to the type's
grouping role, measure refs to its value role, so nothing is silently dropped.
Field projections: ``{"Column"|"Measure": {"Expression": {"SourceRef": {"Entity": table}},
"Property": name}}`` with ``queryRef`` ``Table.Name`` and ``nativeQueryRef`` ``Name``;
a measure's Entity is its home table from ``spec.measures``.

Pages: 1280x720 (FitToPage); a page grows to fit visuals that extend beyond it. A spec with
no pages yields one blank "Page 1"; ``report_notes(spec)`` then returns ``EMPTY_REPORT_FLAG``
for REPORT.md (the compiler never mutates the spec). ``report.json`` has an empty
``themeCollection`` (Desktop's built-in default theme; no theme files). Nothing from ``spec.flags`` or the MySQL connection is written. Recompiling
deletes ``<out_dir>/definition`` first, only when ``out_dir`` is named ``*.Report``.
Files are UTF-8 without BOM, LF, 2-space JSON with a fixed key order and trailing newline.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from mstr2pbi.models import PageSpec, ReportSpec, VisualSpec, parse_ref

SCHEMA_BASE = "https://developer.microsoft.com/json-schemas/fabric/item/report/"
PBIR_SCHEMA_VERSION = "2.0.0"      # definitionProperties (definition.pbir)
VERSION_SCHEMA_VERSION = "1.0.0"   # versionMetadata
REPORT_SCHEMA_VERSION = "3.3.0"    # report
PAGES_SCHEMA_VERSION = "1.1.0"     # pagesMetadata
PAGE_SCHEMA_VERSION = "2.1.0"      # page
VISUAL_SCHEMA_VERSION = "2.9.0"    # visualContainer
PBIR_SCHEMA = SCHEMA_BASE + f"definitionProperties/{PBIR_SCHEMA_VERSION}/schema.json"
VERSION_SCHEMA = SCHEMA_BASE + f"definition/versionMetadata/{VERSION_SCHEMA_VERSION}/schema.json"
REPORT_SCHEMA = SCHEMA_BASE + f"definition/report/{REPORT_SCHEMA_VERSION}/schema.json"
PAGES_SCHEMA = SCHEMA_BASE + f"definition/pagesMetadata/{PAGES_SCHEMA_VERSION}/schema.json"
PAGE_SCHEMA = SCHEMA_BASE + f"definition/page/{PAGE_SCHEMA_VERSION}/schema.json"
VISUAL_SCHEMA = SCHEMA_BASE + f"definition/visualContainer/{VISUAL_SCHEMA_VERSION}/schema.json"
PBIR_VERSION = "4.0"           # definition.pbir: >= 4.0 allows the PBIR definition folder
PBIR_FORMAT_VERSION = "2.0.0"  # definition/version.json
PAGE_WIDTH = 1280
PAGE_HEIGHT = 720
EMPTY_REPORT_FLAG = ("Dossier spec has no pages: the report contains one blank page "
                     "(needs manual build).")
PLACEHOLDER_ANNOTATION = "MSTR2PBI_Placeholder"
_BLANK_PAGE_KEY = "mstr2pbi:blank-page"

VISUAL_KIND_MAP: dict[str, str] = {
    "table": "tableEx", "grid": "tableEx", "table_ex": "tableEx",
    "matrix": "pivotTable", "crosstab": "pivotTable", "pivot": "pivotTable",
    "heatmap": "pivotTable", "heat_map": "pivotTable",
    "bar": "clusteredBarChart", "clustered_bar": "clusteredBarChart",
    "horizontal_bar": "clusteredBarChart",
    "column": "clusteredColumnChart", "clustered_column": "clusteredColumnChart",
    "bar_chart": "clusteredColumnChart", "vertical_bar": "clusteredColumnChart",
    "stacked_bar": "barChart", "stacked_column": "columnChart",
    "line": "lineChart", "line_chart": "lineChart",
    "area": "areaChart", "area_chart": "areaChart", "stacked_area": "stackedAreaChart",
    "pie": "pieChart", "pie_chart": "pieChart",
    "donut": "donutChart", "ring": "donutChart", "ring_chart": "donutChart",
    "scatter": "scatterChart", "bubble": "scatterChart", "scatter_chart": "scatterChart",
    "bubble_chart": "scatterChart",
    "card": "card", "kpi": "card", "comparison_kpi": "card",
    "multi_row_card": "multiRowCard", "multi_kpi": "multiRowCard",
    "gauge": "gauge",
    "slicer": "slicer", "selector": "slicer", "filter": "slicer",
    "treemap": "treemap", "tree_map": "treemap",
    "text": "textbox", "textbox": "textbox", "text_box": "textbox",
}

_CHART_ROLES = {
    "category": "Category", "axis": "Category", "x": "Category", "x_axis": "Category",
    "rows": "Category", "group": "Category", "attributes": "Category",
    "values": "Y", "value": "Y", "y": "Y", "y_axis": "Y", "measures": "Y", "metrics": "Y",
    "data": "Y",
    "legend": "Series", "series": "Series", "color": "Series", "columns": "Series",
    "break_by": "Series",
}
# visualType -> (ordered data roles, spec role -> data role, column default, measure default)
ROLE_MAP: dict[str, tuple[tuple[str, ...], dict[str, str], str, str]] = {
    "tableEx": (("Values",), {}, "Values", "Values"),
    "pivotTable": (("Rows", "Columns", "Values"), {
        "rows": "Rows", "category": "Rows", "axis": "Rows", "group": "Rows", "y_axis": "Rows",
        "attributes": "Rows",
        "columns": "Columns", "legend": "Columns", "series": "Columns", "x_axis": "Columns",
        "values": "Values", "value": "Values", "measures": "Values", "metrics": "Values",
        "data": "Values", "color": "Values"}, "Rows", "Values"),
    "pieChart": (("Category", "Series", "Y"), {
        "category": "Category", "legend": "Category", "axis": "Category", "rows": "Category",
        "group": "Category", "series": "Category", "attributes": "Category",
        "details": "Series",
        "values": "Y", "value": "Y", "y": "Y", "measures": "Y", "metrics": "Y", "size": "Y",
        "angle": "Y", "data": "Y"}, "Category", "Y"),
    "scatterChart": (("Category", "Series", "X", "Y", "Size"), {
        "category": "Category", "details": "Category", "rows": "Category", "group": "Category",
        "attributes": "Category",
        "legend": "Series", "series": "Series", "color": "Series",
        "x": "X", "x_axis": "X", "y": "Y", "y_axis": "Y", "values": "Y", "value": "Y",
        "measures": "Y", "metrics": "Y", "size": "Size"}, "Category", "Y"),
    "card": (("Values",), {}, "Values", "Values"),
    "multiRowCard": (("Values",), {}, "Values", "Values"),
    "slicer": (("Values",), {}, "Values", "Values"),
    "gauge": (("Y", "MinValue", "MaxValue", "TargetValue"), {
        "values": "Y", "value": "Y", "y": "Y", "measures": "Y", "metrics": "Y",
        "min": "MinValue", "minimum": "MinValue", "max": "MaxValue", "maximum": "MaxValue",
        "target": "TargetValue", "goal": "TargetValue"}, "Y", "Y"),
    "treemap": (("Group", "Details", "Values"), {
        "category": "Group", "group": "Group", "rows": "Group", "axis": "Group",
        "legend": "Group", "attributes": "Group", "details": "Details",
        "values": "Values", "value": "Values", "size": "Values", "y": "Values",
        "measures": "Values", "metrics": "Values"}, "Group", "Values"),
}
for _vt in ("clusteredBarChart", "clusteredColumnChart", "barChart", "columnChart",
            "lineChart", "areaChart", "stackedAreaChart"):
    ROLE_MAP[_vt] = (("Category", "Series", "Y"), _CHART_ROLES, "Category", "Y")
ROLE_MAP["donutChart"] = ROLE_MAP["pieChart"]


# ---------------------------------------------------------------- helpers
def object_id(*parts: str) -> str:
    """Stable 20-hex PBIR object name from spec keys."""
    return hashlib.sha1("\x00".join(parts).encode("utf-8")).hexdigest()[:20]


def dump_json(obj: dict) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def _write(path: Path, obj: dict, written: list[Path]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dump_json(obj).encode("utf-8"))
    written.append(path)


def _literal(value: str) -> dict:
    return {"expr": {"Literal": {"Value": "'" + value.replace("'", "''") + "'"}}}


_TRUE = {"expr": {"Literal": {"Value": "true"}}}


def _norm_kind(kind: str) -> str:
    return kind.strip().lower().replace("-", "_").replace(" ", "_")


def _num(v: float) -> int | float:
    return int(v) if float(v).is_integer() else round(float(v), 4)


# ---------------------------------------------------------------- visuals
def _projection(ref: str, measure_tables: dict[str, str]) -> dict:
    table, name = parse_ref(ref)
    if table is None:
        if name not in measure_tables:
            raise ValueError(f"binding references unknown measure {name!r}")
        table, kind = measure_tables[name], "Measure"
    else:
        kind = "Column"
    return {"field": {kind: {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}},
            "queryRef": f"{table}.{name}", "nativeQueryRef": name}


def _query_state(vtype: str, bindings: dict[str, list[str]],
                 measure_tables: dict[str, str]) -> dict:
    roles, synonyms, col_default, measure_default = ROLE_MAP[vtype]
    buckets: dict[str, list[dict]] = {r: [] for r in roles}
    seen: dict[str, set[str]] = {r: set() for r in roles}
    for spec_role, refs in bindings.items():
        target = synonyms.get(_norm_kind(spec_role))
        for ref in refs:
            is_measure = parse_ref(ref)[0] is None
            role = target or (measure_default if is_measure else col_default)
            if ref in seen[role]:
                continue
            seen[role].add(ref)
            buckets[role].append(_projection(ref, measure_tables))
    return {r: {"projections": buckets[r]} for r in roles if buckets[r]}


def _textbox(paragraphs: list[str]) -> dict:
    return {"visualType": "textbox",
            "objects": {"general": [{"properties": {"paragraphs": [
                {"textRuns": [{"value": p}]} for p in paragraphs]}}]}}


def _visual_body(v: VisualSpec, measure_tables: dict[str, str]) -> tuple[dict, str | None]:
    """(visual config, placeholder kind or None)."""
    kind = _norm_kind(v.kind)
    vtype = VISUAL_KIND_MAP.get(kind)
    if v.placeholder or vtype is None:
        lines = [v.title] if v.title else []
        lines.append(f"Original MSTR visual type: {v.kind} - needs manual build")
        return _textbox(lines), v.kind
    if vtype == "textbox":
        return _textbox([v.title or " "]), None
    body: dict = {"visualType": vtype,
                  "query": {"queryState": _query_state(vtype, v.bindings, measure_tables)}}
    if v.title:
        body["visualContainerObjects"] = {"title": [{"properties": {
            "show": _TRUE, "text": _literal(v.title)}}]}
    body["drillFilterOtherVisuals"] = True
    return body, None


def _visual_json(name: str, index: int, v: VisualSpec, measure_tables: dict[str, str]) -> dict:
    body, placeholder_kind = _visual_body(v, measure_tables)
    box = v.position
    doc: dict = {
        "$schema": VISUAL_SCHEMA,
        "name": name,
        "position": {"x": _num(max(box.x, 0)), "y": _num(max(box.y, 0)), "z": index * 1000,
                     "height": _num(max(box.height, 1)), "width": _num(max(box.width, 1)),
                     "tabOrder": index * 1000},
        "visual": body,
    }
    if placeholder_kind is not None:
        doc["annotations"] = [{"name": PLACEHOLDER_ANNOTATION, "value": placeholder_kind}]
    return doc


# ---------------------------------------------------------------- pages / report
def _page_size(page: PageSpec) -> tuple[int | float, int | float]:
    w, h = PAGE_WIDTH, PAGE_HEIGHT
    for v in page.visuals:
        b = v.position
        w = max(w, max(b.x, 0) + max(b.width, 1))
        h = max(h, max(b.y, 0) + max(b.height, 1))
    return _num(w), _num(h)


def _check(spec: ReportSpec) -> None:
    keys: set[str] = set()
    for p in spec.pages:
        if p.key in keys:
            raise ValueError(f"duplicate page key {p.key!r}")
        keys.add(p.key)
        vkeys: set[str] = set()
        for v in p.visuals:
            if v.key in vkeys:
                raise ValueError(f"duplicate visual key {v.key!r} on page {p.key!r}")
            vkeys.add(v.key)


def _report_json() -> dict:
    return {
        "$schema": REPORT_SCHEMA,
        # required by the schema; left empty (no baseTheme / resourcePackages / StaticResources)
        # so Desktop applies its built-in default theme instead of a half-referenced one
        "themeCollection": {},
        "settings": {
            "useStylableVisualContainerHeader": True,
            "defaultFilterActionIsDataFilter": True,
            "defaultDrillFilterOtherVisuals": True,
            "allowChangeFilterTypes": True,
            "useEnhancedTooltips": True,
        },
    }


def report_notes(spec: ReportSpec) -> list[str]:
    """Spec-level notes that the compiled report implies (for REPORT.md); pure."""
    return [EMPTY_REPORT_FLAG] if not spec.pages else []


def compile_report(spec: ReportSpec, out_dir: Path, model_dir_name: str) -> list[Path]:
    """Write the PBIR report for ``spec`` into ``out_dir`` (a ``*.Report`` folder)."""
    out_dir = Path(out_dir)
    if not out_dir.name.endswith(".Report"):
        raise ValueError(f"out_dir must be a '<name>.Report' folder, got {out_dir.name!r}")
    if not model_dir_name or "/" in model_dir_name or "\\" in model_dir_name:
        raise ValueError(f"model_dir_name must be a sibling folder name, got {model_dir_name!r}")
    _check(spec)
    measure_tables = {m.name: m.table for m in spec.measures}
    definition = out_dir / "definition"
    if definition.exists():
        shutil.rmtree(definition)
    written: list[Path] = []
    _write(out_dir / "definition.pbir", {
        "$schema": PBIR_SCHEMA, "version": PBIR_VERSION,
        "datasetReference": {"byPath": {"path": f"../{model_dir_name}"}}}, written)
    _write(definition / "version.json",
           {"$schema": VERSION_SCHEMA, "version": PBIR_FORMAT_VERSION}, written)
    _write(definition / "report.json", _report_json(), written)

    pages = list(spec.pages)
    if not pages:
        pages = [PageSpec(key=_BLANK_PAGE_KEY, name="Page 1")]
    order: list[str] = []
    page_files: list[tuple[Path, dict]] = []
    for i, page in enumerate(pages, start=1):
        pname = object_id("page", page.key)
        order.append(pname)
        width, height = _page_size(page)
        pdir = definition / "pages" / pname
        page_files.append((pdir / "page.json", {
            "$schema": PAGE_SCHEMA, "name": pname,
            "displayName": page.name or f"Page {i}", "displayOption": "FitToPage",
            "height": height, "width": width}))
        for j, v in enumerate(page.visuals):
            vname = object_id("visual", page.key, v.key)
            page_files.append((pdir / "visuals" / vname / "visual.json",
                               _visual_json(vname, j, v, measure_tables)))
    _write(definition / "pages" / "pages.json",
           {"$schema": PAGES_SCHEMA, "pageOrder": order, "activePageName": order[0]}, written)
    for path, doc in page_files:
        _write(path, doc, written)
    return written
