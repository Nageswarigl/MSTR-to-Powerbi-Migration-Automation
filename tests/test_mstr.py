import json
from collections import Counter
from pathlib import Path

import pytest
import responses
from responses import matchers

from mstr2pbi.config import MstrSettings
from mstr2pbi.models import Dossier
from mstr2pbi.sources.mstr import (
    AmbiguousDossierError,
    DossierNotFoundError,
    MstrClient,
    MstrError,
    api_base_url,
    normalize_dossier,
)

FIX = Path(__file__).parent / "fixtures"
BASE = "https://mstr.example.com/Library/api"
PROJECT = "0123456789ABCDEF0123456789ABCDEF"
DOSSIER = "AAAABBBBCCCCDDDDEEEEFFFF00001111"


def _settings(**kw):
    data = dict(
        url="https://mstr.example.com/MicroStrategy/servlet/mstrWeb",
        username="tester",
        password="s3cret-pw",
        project_id=PROJECT,
    )
    data.update(kw)
    return MstrSettings(**data)


def _login(rsps):
    rsps.add(
        responses.POST,
        f"{BASE}/auth/login",
        status=204,
        headers={"X-MSTR-AuthToken": "tok-123"},
        match=[matchers.json_params_matcher(
            {"username": "tester", "password": "s3cret-pw", "loginMode": 1})],
    )


def _load(rel):
    return json.loads((FIX / rel).read_text(encoding="utf-8"))


# ---------- base URL / auth ----------
@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://h.example.com/MicroStrategy/servlet/mstrWeb", "https://h.example.com/Library/api"),
        ("https://h.example.com/MicroStrategyLibrary/api/", "https://h.example.com/MicroStrategyLibrary/api"),
        ("https://h.example.com/Library", "https://h.example.com/Library/api"),
        ("https://h.example.com", "https://h.example.com/Library/api"),
    ],
)
def test_api_base_url(url, expected):
    assert api_base_url(url) == expected


@responses.activate
def test_login_sets_token_and_project_headers():
    _login(responses)
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}", json={"id": DOSSIER, "name": "x"},
                  match=[matchers.header_matcher({"X-MSTR-AuthToken": "tok-123",
                                                  "X-MSTR-ProjectID": PROJECT})])
    c = MstrClient(_settings())
    c.login()
    assert c.get_object("dossier", DOSSIER)["id"] == DOSSIER
    assert responses.calls[1].request.params == {"type": "55"}


@responses.activate
def test_login_failure_does_not_leak_password():
    responses.add(responses.POST, f"{BASE}/auth/login", status=401,
                  json={"code": "ERR003", "message": "Login failure"})
    with pytest.raises(MstrError) as ei:
        MstrClient(_settings()).login()
    assert "s3cret-pw" not in str(ei.value)
    assert "401" in str(ei.value)


@responses.activate
def test_methods_log_in_lazily():
    _login(responses)
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}", json={"id": DOSSIER})
    MstrClient(_settings()).get_object("55", DOSSIER)
    assert [c.request.method for c in responses.calls] == ["POST", "GET"]


@responses.activate
def test_expired_session_relogs_in_once():
    _login(responses)
    _login(responses)
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}", status=401,
                  json={"code": "ERR009", "message": "session expired"})
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}", json={"id": DOSSIER})
    assert MstrClient(_settings()).get_object("dossier", DOSSIER) == {"id": DOSSIER}
    assert [c.request.method for c in responses.calls] == ["POST", "GET", "POST", "GET"]


# ---------- find_dossier ----------
def _search_result(*items):
    return {"totalItems": len(items),
            "result": [{"id": i, "name": n, "type": 55, "subtype": st} for i, n, st in items]}


@responses.activate
def test_find_dossier_ambiguous_name_lists_candidates():
    _login(responses)
    responses.add(
        responses.GET, f"{BASE}/searches/results",
        json=_search_result(("A" * 32, "Sales", 14081), ("B" * 32, "sales", 14081),
                            ("C" * 32, "Sales", 14080)),
        match=[matchers.query_param_matcher(
            {"name": "Sales", "pattern": "2", "type": "55", "limit": "200"})],
    )
    with pytest.raises(AmbiguousDossierError) as ei:
        MstrClient(_settings()).find_dossier("Sales")
    # classic document (subtype 14080) is not a dossier candidate
    assert ei.value.candidates == [("A" * 32, "Sales"), ("B" * 32, "sales")]
    assert "A" * 32 in str(ei.value)


@responses.activate
def test_find_dossier_unique_name_returns_id():
    _login(responses)
    responses.add(responses.GET, f"{BASE}/searches/results",
                  json=_search_result(("A" * 32, "Sales", 14081)))
    assert MstrClient(_settings()).find_dossier("Sales") == "A" * 32


@responses.activate
def test_find_dossier_not_found():
    _login(responses)
    responses.add(responses.GET, f"{BASE}/searches/results", json=_search_result())
    with pytest.raises(DossierNotFoundError):
        MstrClient(_settings()).find_dossier("Nope")


@responses.activate
def test_find_dossier_by_id_skips_search():
    _login(responses)
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}",
                  json={"id": DOSSIER, "name": "x", "type": 55, "subtype": 14081})
    assert MstrClient(_settings()).find_dossier(DOSSIER.lower()) == DOSSIER
    assert not any("searches" in c.request.url for c in responses.calls)


@responses.activate
def test_find_dossier_unknown_id_raises_not_found():
    _login(responses)
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}", status=404,
                  json={"code": "ERR004", "message": "The object does not exist in the metadata."})
    with pytest.raises(DossierNotFoundError):
        MstrClient(_settings()).find_dossier(DOSSIER)


def test_project_id_required():
    with pytest.raises(MstrError, match="project_id"):
        MstrClient(_settings(project_id=None)).find_dossier("x")


# ---------- get_dossier_definition ----------
@responses.activate
def test_get_dossier_definition_bundles_and_strips_data():
    _login(responses)
    definition = {
        "id": DOSSIER, "name": "D", "datasets": [],
        "chapters": [{"key": "K1", "name": "C", "pages": [{
            "key": "K2", "name": "P",
            "visualizations": [{"key": "V1", "name": "v", "visualizationType": "grid"}],
            "panelStacks": [{"key": "S", "name": "s", "panels": [{"key": "PN", "name": "p",
                             "visualizations": [{"key": "V2", "name": "v2",
                                                 "visualizationType": "bar_chart"}]}]}],
        }]}],
    }
    responses.add(responses.GET, f"{BASE}/v2/dossiers/{DOSSIER}/definition", json=definition)
    responses.add(responses.POST, f"{BASE}/dossiers/{DOSSIER}/instances", status=201,
                  json={"mid": "INST"})
    instance = {
        "n": "D", "prefs": {"big": True},
        "datasets": {"DS": {"name": "ds", "type": 3, "st": 768, "dsc": "", "state": 1,
                            "att": [{"t": 12, "n": "A", "did": "A1", "card": 0,
                                     "fs": [{"fid": "F", "fnm": "ID", "t": 21}]}],
                            "mx": [{"t": 4, "n": "M", "did": "M1", "um": True, "isSmart": True,
                                    "f": "[X] / [Y]", "mexp": {"ft": 1}, "nf": {"nfs": "0"}}]}},
        "defn": {"layouts": [{"k": "K1", "title": "C", "loaded": True, "fmts": {},
                              "units": {"V1": {"pnk": "K2", "t": 521, "n": "v", "ttl": "v",
                                               "fmts": {"top": "1px", "left": "2px",
                                                        "width": "3px", "height": "4px",
                                                        "font": "x"},
                                               "gpp": {}}}}]},
    }
    responses.add(responses.GET, f"{BASE}/dossiers/{DOSSIER}/instances/INST", json=instance)
    for vk in ("V1", "V2"):
        responses.add(
            responses.GET,
            f"{BASE}/v2/dossiers/{DOSSIER}/instances/INST/chapters/K1/visualizations/{vk}",
            json={"key": vk, "name": "v", "definition": {"grid": {
                "rows": [{"id": "A1", "name": "A", "type": "attribute", "forms": [],
                          "elements": [{"formValues": ["secret value"], "id": "hX;A1"}]}],
                "columns": [{"id": "0" * 32, "name": "Metrics", "type": "templateMetrics",
                             "elements": [{"id": "M1", "name": "M", "type": "metric",
                                           "min": 1, "max": 9}]}]}},
                  "data": {"headers": ["secret value"]}},
            match=[matchers.query_param_matcher({"limit": "1"})],
        )
    responses.add(responses.GET, f"{BASE}/documents/{DOSSIER}/prompts", json=[])

    bundle = MstrClient(_settings()).get_dossier_definition(DOSSIER)
    assert bundle["definition"] == definition
    assert set(bundle["visualizations"]) == {"V1", "V2"}
    text = json.dumps(bundle)
    assert "secret value" not in text
    assert '"min"' not in text and "prefs" not in text and "mexp" not in text
    assert bundle["instance"]["datasets"]["DS"]["mx"][0]["f"] == "[X] / [Y]"
    unit = bundle["instance"]["layouts"][0]["units"]["V1"]
    assert unit["fmts"] == {"top": "1px", "left": "2px", "width": "3px", "height": "4px"}
    assert bundle["prompts"] == []


# ---------- get_lineage ----------
@responses.activate
def test_get_lineage_maps_objects_to_sql_columns():
    _login(responses)
    responses.add(responses.POST, f"{BASE}/dossiers/{DOSSIER}/instances", status=201,
                  json={"mid": "INST"})
    responses.add(responses.GET, f"{BASE}/dossiers/{DOSSIER}/instances/INST/datasets/sqlView",
                  json={"datasets": [{"id": "DS", "name": "ds",
                                      "sqlStatement": "select a.x AS region_id from sch.v a"}]})
    responses.add(responses.GET, f"{BASE}/model/reports/DS", json={
        "information": {"objectId": "DS", "name": "ds", "subType": "report_grid"},
        "sourceType": "custom_sql_free_form",
        "dataSource": {"table": {
            "physicalTable": {
                "columns": [{"id": "C1", "name": "region_id",
                             "dataType": {"type": "fixed_length_string", "precision": 0, "scale": 0}},
                            {"id": "C2", "name": "revenue",
                             "dataType": {"type": "numeric", "precision": 0, "scale": 0}}],
                "sqlExpression": {"tree": {"children": [
                    {"type": "constant", "variant": {"type": "string",
                                                     "value": "select a.x AS region_id from sch.v a"}}]}}},
            "attributes": [{"id": "A1", "name": "Region", "forms": [
                {"id": "F1", "name": "ID", "expression": {"tree": {
                    "type": "column_reference", "objectId": "C1", "name": "region_id"}}}]}],
            "metrics": [{"id": "M1", "name": "Revenue", "expression": {"tree": {
                "type": "column_reference", "objectId": "C2", "name": "revenue"}}}],
        }},
    })
    lin = MstrClient(_settings()).get_lineage(DOSSIER)
    (ds,) = lin["datasets"]
    assert ds["id"] == "DS" and ds["source_type"] == "custom_sql_free_form"
    assert ds["sql"] == "select a.x AS region_id from sch.v a"
    assert ds["columns"][0] == {"id": "C1", "name": "region_id", "data_type": "fixed_length_string"}
    assert ds["attributes"] == [{"id": "A1", "name": "Region",
                                 "forms": [{"id": "F1", "name": "ID", "column": "region_id"}]}]
    assert ds["metrics"] == [{"id": "M1", "name": "Revenue", "column": "revenue"}]


@responses.activate
def test_get_lineage_records_model_api_errors():
    _login(responses)
    responses.add(responses.POST, f"{BASE}/dossiers/{DOSSIER}/instances", status=201,
                  json={"mid": "INST"})
    responses.add(responses.GET, f"{BASE}/dossiers/{DOSSIER}/instances/INST/datasets/sqlView",
                  json={"datasets": [{"id": "DS", "name": "ds", "sqlStatement": "select 1"}]})
    responses.add(responses.GET, f"{BASE}/model/reports/DS", status=403,
                  json={"errors": [{"code": "8004cb09", "message": "no privilege"}]})
    (ds,) = MstrClient(_settings()).get_lineage(DOSSIER)["datasets"]
    assert ds["sql"] == "select 1"
    assert ds["attributes"] == [] and ds["metrics"] == []
    assert "403" in ds["error"]


# ---------- normalize_dossier ----------
def test_normalize_handles_dossier_with_no_pages():
    d = normalize_dossier({"definition": {"id": "X", "name": "Empty", "chapters": []}})
    assert isinstance(d, Dossier)
    assert d.pages == [] and d.datasets == [] and d.prompts == []
    # bare v2 definition is accepted too
    d2 = normalize_dossier({"id": "X", "name": "Empty",
                            "chapters": [{"key": "K1", "name": "C", "pages": []}]})
    assert d2.pages == []


def test_normalize_synthetic_advanced_dossier():
    d = normalize_dossier(_load("synthetic/advanced_dossier.json"))
    assert d.id == "5A1E0000000000000000000000000001"
    assert [p.name for p in d.pages] == ["Overview / Summary", "Detail / Empty page"]
    assert [p.key for p in d.pages] == ["K2", "K4"]
    page = d.pages[0]
    by_key = {v.key: v for v in page.visuals}
    assert [v.mstr_type for v in page.visuals] == [
        "bar_chart", "kpi", "line_chart", "sankey_diagram", "field:text"]

    bar = by_key["W5A1E00000000000000000000000000V1"]
    assert [(f.name, f.kind, f.form) for f in bar.rows] == [("Region", "attribute", "DESC")]
    assert [(f.name, f.kind) for f in bar.metrics] == [("Revenue", "metric")]
    assert bar.position.model_dump() == {"x": 20, "y": 10, "width": 400, "height": 300}
    assert bar.raw["selector"]["selectorType"] == "visualization_as_filter"

    kpi = by_key["W5A1E00000000000000000000000000V2"]
    (m,) = kpi.metrics
    assert m.kind == "derived_metric" and m.formula == "([Revenue] - [Cost]) / [Revenue]"

    line = by_key["W5A1E00000000000000000000000000V3"]
    assert [f.name for f in line.metrics] == ["Revenue", "Cost"]
    assert line.rows == [] and [f.name for f in line.columns] == ["Order date"]
    assert line.raw["panel_stack"] == {"key": "W5A1E00000000000000000000000000P0",
                                       "name": "Panel Stack 1",
                                       "panel_key": "W5A1E00000000000000000000000000P1",
                                       "panel_name": "Trend", "current": True}
    assert line.position.width == 500.5

    sankey = by_key["W5A1E00000000000000000000000000V4"]
    assert sankey.position is None and sankey.metrics == []
    assert sankey.raw["binding_missing"] is True

    filters = {f.key: f for f in page.filters}
    region = filters["W5A1E00000000000000000000000000F1"]
    assert region.target.name == "Region" and region.target.kind == "attribute"
    assert region.operator == "in" and region.values == ["East", "West"]
    assert region.raw["scope"] == "chapter"
    assert filters["W5A1E00000000000000000000000000S1"].operator == "all"
    excl = filters["W5A1E00000000000000000000000000S2"]
    assert excl.operator == "not_in" and excl.values == ["North"]
    assert excl.raw["targets"] == ["W5A1E00000000000000000000000000V1"]
    vaf = filters["W5A1E00000000000000000000000000V1"]
    assert vaf.operator == "visualization_as_filter" and vaf.target is None

    assert d.pages[1].visuals == [] and d.pages[1].filters == []
    assert [(p.key, p.name, p.kind, p.default) for p in d.prompts] == [
        ("P1", "Choose year", "ELEMENTS", "2026"), ("P2", "Minimum revenue", "VALUE", "1000")]
    assert [(ds.id, ds.name, ds.kind) for ds in d.datasets] == [
        ("5A1E00000000000000000000000000D1", "sales_dataset", "report")]


SAMPLES = sorted((FIX / "mstr").glob("dossier_*.json"))


def _expected_from_raw(raw):
    """Independent tally of the raw definition: page count, visual types, field kinds."""
    pages, types, kinds = 0, Counter(), Counter()
    derived = {m["did"] for ds in raw["instance"]["datasets"].values()
               for m in ds.get("mx", []) if m.get("um")}
    for ch in raw["definition"]["chapters"]:
        for p in ch["pages"]:
            pages += 1
            vis = list(p.get("visualizations", []))
            for ps in p.get("panelStacks", []):
                for pn in ps["panels"]:
                    vis += pn.get("visualizations", [])
            units = {k: u for lay in raw["instance"]["layouts"] for k, u in lay["units"].items()}
            for v in vis:
                # custom visuals may lack visualizationType: fall back to the layout's vis name
                types[v.get("visualizationType")
                      or units.get(v["key"], {}).get("vis", {}).get("vn")] += 1
                grid = raw["visualizations"].get(v["key"], {}).get("definition", {}).get("grid", {})
                for unit in grid.get("rows", []) + grid.get("columns", []):
                    if unit["type"] == "templateMetrics":
                        for e in unit["elements"]:
                            kinds["derived_metric" if e.get("derived") or e["id"] in derived
                                  else "metric"] += 1
                    else:
                        kinds["attribute"] += 1
            for f in p.get("fields", []):
                types[f"field:{f['fieldType']}"] += 1
    return pages, types, kinds


def test_sample_fixtures_exist():
    assert len(SAMPLES) == 2


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_normalize_dossier_sample_fixture(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    d = normalize_dossier(raw)
    pages, types, kinds = _expected_from_raw(raw)
    assert len(d.pages) == pages
    assert Counter(v.mstr_type for p in d.pages for v in p.visuals) == types
    got = Counter(f.kind for p in d.pages for v in p.visuals
                  for f in v.rows + v.columns + v.metrics)
    assert got == kinds
    # every visualization (not text/shape fields) has a position from the layout
    assert all(v.position is not None for p in d.pages for v in p.visuals
               if not v.mstr_type.startswith("field:"))


def test_normalize_sample_fixture_known_values():
    """Pinned values for the two anonymised sample dossiers (spike, 2026-12-01)."""
    a = normalize_dossier(_load("mstr/dossier_a.json"))
    assert len(a.pages) == 1
    assert Counter(v.mstr_type for v in a.pages[0].visuals) == {"grid": 1}
    assert len(a.pages[0].filters) == 2
    b = normalize_dossier(_load("mstr/dossier_b.json"))
    assert len(b.pages) == 4
    vt = Counter(v.mstr_type for p in b.pages for v in p.visuals if not v.mstr_type.startswith("field:"))
    assert vt == {"grid": 22, "comparison_kpi": 18, "bar_chart": 3, "line_chart": 2,
                  "heat_map": 1, "kpi": 1, "QuillEditor": 1}
    assert any(f.kind == "derived_metric" and f.formula
               for p in b.pages for v in p.visuals for f in v.metrics)
