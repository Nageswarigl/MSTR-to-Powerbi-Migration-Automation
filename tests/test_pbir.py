"""Tests for the PBIR report compiler (Task 7)."""
import json
import re
from pathlib import Path

import pytest

from mstr2pbi.compile.pbir import (
    EMPTY_REPORT_FLAG, PAGE_HEIGHT, PAGE_WIDTH, VISUAL_KIND_MAP, compile_report, report_notes,
)
from mstr2pbi.models import (
    Box, ColumnSpec, MeasureSpec, PageSpec, ReportSpec, TableSpec, VisualSpec, col_ref,
    measure_ref,
)

FACT = "O'Brien Sales [EU]"
DIM = "Clienté \"VIP\""
BOX = Box(x=10, y=20, width=300, height=200)
MODEL_DIR = "Sales.SemanticModel"


def tables() -> list[TableSpec]:
    return [
        TableSpec(name=DIM, role="dimension", columns=[
            ColumnSpec(name="CustomerID", data_type="int", source_column="customer_id"),
            ColumnSpec(name="Région [x]", data_type="varchar(20)", source_column="region"),
        ]),
        TableSpec(name=FACT, role="fact", columns=[
            ColumnSpec(name="CustomerID", data_type="int", source_column="customer_id"),
            ColumnSpec(name="Amount", data_type="decimal(10,2)", source_column="amount"),
        ]),
    ]


def measures() -> list[MeasureSpec]:
    return [MeasureSpec(name="Margin % ]x'", table=FACT, dax="1"),
            MeasureSpec(name="Total", table=FACT, dax=f"SUM({col_ref(FACT, 'Amount')})")]


def make_spec(pages: list[PageSpec], **over) -> ReportSpec:
    base = dict(name="Sales", mysql_host="example.invalid", mysql_database="sample_datamart",
                tables=tables(), measures=measures(), pages=pages)
    base.update(over)
    return ReportSpec(**base)


def visual(key="v1", kind="bar", title="Sales by region", bindings=None, placeholder=False,
           box=BOX) -> VisualSpec:
    if bindings is None:
        bindings = {"category": [col_ref(DIM, "Région [x]")], "values": [measure_ref("Total")]}
    return VisualSpec(key=key, kind=kind, title=title, bindings=bindings, position=box,
                      placeholder=placeholder)


def load(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def report_dir(tmp_path: Path) -> Path:
    return tmp_path / "Sales.Report"


def visual_files(rdir: Path) -> list[Path]:
    return sorted((rdir / "definition" / "pages").glob("*/visuals/*/visual.json"))


def page_files(rdir: Path) -> list[Path]:
    return sorted((rdir / "definition" / "pages").glob("*/page.json"))


def read_tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def projections(v: dict) -> dict[str, list[dict]]:
    qs = v["visual"]["query"]["queryState"]
    return {role: st["projections"] for role, st in qs.items()}


# ------------------------------------------------------------------ brief-named tests
def test_visual_json_binds_fields_from_spec(tmp_path):
    spec = make_spec([PageSpec(key="p1", name="Overview", visuals=[visual()])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    [vf] = visual_files(rdir)
    v = load(vf)
    assert v["visual"]["visualType"] == VISUAL_KIND_MAP["bar"]
    proj = projections(v)
    assert list(proj) == ["Category", "Y"]
    [cat] = proj["Category"]
    assert cat["field"] == {"Column": {"Expression": {"SourceRef": {"Entity": DIM}},
                                       "Property": "Région [x]"}}
    assert cat["queryRef"] == f"{DIM}.Région [x]"
    [y] = proj["Y"]
    assert y["field"] == {"Measure": {"Expression": {"SourceRef": {"Entity": FACT}},
                                      "Property": "Total"}}
    assert y["queryRef"] == f"{FACT}.Total"
    assert v["position"]["x"] == 10 and v["position"]["y"] == 20
    assert v["position"]["width"] == 300 and v["position"]["height"] == 200


def test_placeholder_visual_is_textbox_with_original_type(tmp_path):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[
        visual(kind="sankey_diagram", title="Flow", bindings={"x": ["anything"]}, placeholder=True)])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    [vf] = visual_files(rdir)
    v = load(vf)
    assert v["visual"]["visualType"] == "textbox"
    assert "query" not in v["visual"]
    text = json.dumps(v["visual"]["objects"], ensure_ascii=False)
    assert "sankey_diagram" in text
    assert "needs manual build" in text
    assert {"name": "MSTR2PBI_Placeholder", "value": "sankey_diagram"} in v["annotations"]


def test_empty_dossier_produces_one_blank_page(tmp_path, schema_validate):
    spec = make_spec([])
    rdir = report_dir(tmp_path)
    written = compile_report(spec, rdir, MODEL_DIR)
    [pf] = page_files(rdir)
    page = load(pf)
    assert page["displayName"] == "Page 1"
    assert not (pf.parent / "visuals").exists()
    pages = load(rdir / "definition" / "pages" / "pages.json")
    assert pages["pageOrder"] == [page["name"]]
    assert spec.flags == []  # compiler is pure: the input spec is not mutated
    assert report_notes(spec) == [EMPTY_REPORT_FLAG]
    before = spec.model_dump_json()
    compile_report(spec, rdir, MODEL_DIR)
    assert spec.model_dump_json() == before
    for p in written:
        schema_validate(p)


def test_page_without_visuals_ok(tmp_path, schema_validate):
    spec = make_spec([PageSpec(key="p1", name="Empty"),
                      PageSpec(key="p2", name="Second", visuals=[visual()])])
    rdir = report_dir(tmp_path)
    written = compile_report(spec, rdir, MODEL_DIR)
    pages = [load(p) for p in page_files(rdir)]
    assert sorted(p["displayName"] for p in pages) == ["Empty", "Second"]
    order = load(rdir / "definition" / "pages" / "pages.json")["pageOrder"]
    names = {p["displayName"]: p["name"] for p in pages}
    assert order == [names["Empty"], names["Second"]]
    assert len(visual_files(rdir)) == 1
    assert report_notes(spec) == []
    assert spec.flags == []
    for p in written:
        schema_validate(p)


# ------------------------------------------------------------------ structure
def test_definition_pbir_points_to_model(tmp_path, schema_validate):
    rdir = report_dir(tmp_path)
    compile_report(make_spec([]), rdir, MODEL_DIR)
    pbir = load(rdir / "definition.pbir")
    assert pbir["version"] == "4.0"
    assert pbir["datasetReference"] == {"byPath": {"path": "../Sales.SemanticModel"}}
    schema_validate(rdir / "definition.pbir")


def test_written_files_layout_and_format(tmp_path):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[visual("a"), visual("b")])])
    rdir = report_dir(tmp_path)
    written = compile_report(spec, rdir, MODEL_DIR)
    rel = sorted(p.relative_to(rdir).as_posix() for p in written)
    assert rel == sorted(read_tree(rdir))
    assert "definition.pbir" in rel
    for f in ("definition/report.json", "definition/version.json", "definition/pages/pages.json"):
        assert f in rel
    pat = re.compile(r"^definition/pages/[0-9a-f]{20}/(page\.json|visuals/[0-9a-f]{20}/visual\.json)$")
    others = [r for r in rel if r.startswith("definition/pages/") and r != "definition/pages/pages.json"]
    assert len(others) == 3 and all(pat.match(r) for r in others)
    for p in written:
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf") and b"\r" not in raw and raw.endswith(b"}\n")
        assert raw.decode("utf-8") == json.dumps(json.loads(raw), indent=2, ensure_ascii=False) + "\n"
    for vf in visual_files(rdir):
        v = load(vf)
        assert v["name"] == vf.parent.name
    for pf in page_files(rdir):
        assert load(pf)["name"] == pf.parent.name
    version = load(rdir / "definition" / "version.json")
    assert version["version"] == "2.0.0"


def test_page_size_default_and_grows_to_fit(tmp_path):
    big = Box(x=1200, y=700, width=300, height=100)
    spec = make_spec([PageSpec(key="p1", name="A", visuals=[visual()]),
                      PageSpec(key="p2", name="B", visuals=[visual(box=big)])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    by_name = {load(p)["displayName"]: load(p) for p in page_files(rdir)}
    assert (by_name["A"]["width"], by_name["A"]["height"]) == (PAGE_WIDTH, PAGE_HEIGHT)
    assert (by_name["B"]["width"], by_name["B"]["height"]) == (1500, 800)


def test_names_are_deterministic_ids_from_keys(tmp_path):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[visual("v1")])])
    a, b = tmp_path / "a" / "X.Report", tmp_path / "b" / "X.Report"
    compile_report(spec, a, MODEL_DIR)
    spec2 = make_spec([PageSpec(key="p1", name="Renamed", visuals=[visual("v1", title="Other")])])
    compile_report(spec2, b, MODEL_DIR)
    assert [p.relative_to(a) for p in visual_files(a)] == [p.relative_to(b) for p in visual_files(b)]


def test_duplicate_keys_rejected(tmp_path):
    with pytest.raises(ValueError, match="duplicate page key"):
        compile_report(make_spec([PageSpec(key="p", name="A"), PageSpec(key="p", name="B")]),
                       report_dir(tmp_path), MODEL_DIR)
    with pytest.raises(ValueError, match="duplicate visual key"):
        compile_report(make_spec([PageSpec(key="p", name="A", visuals=[visual("v"), visual("v")])]),
                       report_dir(tmp_path), MODEL_DIR)


def test_compile_twice_identical_bytes(tmp_path):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[
        visual("a"), visual("b", kind="table"), visual("c", kind="weird", placeholder=False)])])
    a, b = tmp_path / "a" / "S.Report", tmp_path / "b" / "S.Report"
    compile_report(spec, a, MODEL_DIR)
    compile_report(spec, b, MODEL_DIR)
    compile_report(spec, b, MODEL_DIR)
    assert read_tree(a) == read_tree(b)


def test_stale_files_removed_on_recompile(tmp_path):
    rdir = report_dir(tmp_path)
    compile_report(make_spec([PageSpec(key="old", name="Old", visuals=[visual()])]), rdir, MODEL_DIR)
    (rdir / "keep.txt").write_text("user file")
    compile_report(make_spec([PageSpec(key="new", name="New")]), rdir, MODEL_DIR)
    assert [load(p)["displayName"] for p in page_files(rdir)] == ["New"]
    assert visual_files(rdir) == []
    assert (rdir / "keep.txt").exists()


def test_out_dir_must_be_report_folder(tmp_path):
    victim = tmp_path / "important"
    (victim / "definition").mkdir(parents=True)
    (victim / "definition" / "data.txt").write_text("x")
    with pytest.raises(ValueError, match=r"\.Report"):
        compile_report(make_spec([]), victim, MODEL_DIR)
    assert (victim / "definition" / "data.txt").exists()


# ------------------------------------------------------------------ visuals
def test_unknown_kind_becomes_placeholder(tmp_path, schema_validate):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[visual(kind="hologram_3d")])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    [vf] = visual_files(rdir)
    v = load(vf)
    assert v["visual"]["visualType"] == "textbox"
    assert "hologram_3d" in json.dumps(v["visual"]["objects"])
    schema_validate(vf)


@pytest.mark.parametrize("kind", ["map", "geo_map", "sankey_diagram", "network"])
def test_unsupported_mstr_kinds_are_placeholders(tmp_path, kind):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[visual(kind=kind)])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    [vf] = visual_files(rdir)
    assert load(vf)["visual"]["visualType"] == "textbox"


def test_visual_kind_map_covers_required_kinds():
    expect = {
        "table": "tableEx", "grid": "tableEx", "matrix": "pivotTable", "heatmap": "pivotTable",
        "heat_map": "pivotTable", "bar": "clusteredBarChart", "column": "clusteredColumnChart",
        "bar_chart": "clusteredColumnChart", "stacked_bar": "barChart",
        "stacked_column": "columnChart", "line": "lineChart", "line_chart": "lineChart",
        "area": "areaChart", "pie": "pieChart", "donut": "donutChart", "scatter": "scatterChart",
        "card": "card", "kpi": "card", "slicer": "slicer", "treemap": "treemap", "text": "textbox",
    }
    for kind, vt in expect.items():
        assert VISUAL_KIND_MAP[kind] == vt, kind


@pytest.mark.parametrize("kind,bindings,expected", [
    ("table", {"rows": ["D"], "values": ["M"]}, {"Values": ["D", "M"]}),
    ("grid", {"columns": ["D"], "metrics": ["M"]}, {"Values": ["D", "M"]}),
    ("heatmap", {"rows": ["D"], "columns": ["F"], "values": ["M"]},
     {"Rows": ["D"], "Columns": ["F"], "Values": ["M"]}),
    ("line", {"x": ["D"], "y": ["M"], "legend": ["F"]},
     {"Category": ["D"], "Y": ["M"], "Series": ["F"]}),
    ("pie", {"legend": ["D"], "values": ["M"]}, {"Category": ["D"], "Y": ["M"]}),
    ("scatter", {"details": ["D"], "x": ["M"], "y": ["M2"]},
     {"Category": ["D"], "X": ["M"], "Y": ["M2"]}),
    ("card", {"values": ["M"]}, {"Values": ["M"]}),
    ("slicer", {"field": ["D"]}, {"Values": ["D"]}),
    ("treemap", {"category": ["D"], "values": ["M"]}, {"Group": ["D"], "Values": ["M"]}),
    # unknown role names are routed by reference type
    ("bar", {"mystery": ["D", "M"]}, {"Category": ["D"], "Y": ["M"]}),
])
def test_role_mapping(tmp_path, kind, bindings, expected):
    refs = {"D": col_ref(DIM, "Région [x]"), "F": col_ref(FACT, "CustomerID"),
            "M": measure_ref("Total"), "M2": measure_ref("Margin % ]x'")}
    names = {"D": "Région [x]", "F": "CustomerID", "M": "Total", "M2": "Margin % ]x'"}
    b = {role: [refs[r] for r in rs] for role, rs in bindings.items()}
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[visual(kind=kind, bindings=b)])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    [vf] = visual_files(rdir)
    got = {role: [list(p["field"].values())[0]["Property"] for p in ps]
           for role, ps in projections(load(vf)).items()}
    assert got == {role: [names[r] for r in rs] for role, rs in expected.items()}


def test_duplicate_ref_in_role_projected_once(tmp_path):
    ref = measure_ref("Total")
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[
        visual(kind="card", bindings={"values": [ref, ref]})])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    [vf] = visual_files(rdir)
    assert len(projections(load(vf))["Values"]) == 1


def test_visual_title_literal_escaped(tmp_path):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[visual(title="Bob's [top] \"10\"")])])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    [vf] = visual_files(rdir)
    title = load(vf)["visual"]["visualContainerObjects"]["title"][0]["properties"]
    assert title["text"] == {"expr": {"Literal": {"Value": "'Bob''s [top] \"10\"'"}}}


def test_tricky_names_round_trip_and_validate(tmp_path, schema_validate):
    b = {"rows": [col_ref(DIM, "Région [x]"), col_ref(FACT, "CustomerID")],
         "values": [measure_ref("Margin % ]x'")]}
    spec = make_spec([PageSpec(key="pàge 'one' [1]", name="Página 'uno' [1] 売上", visuals=[
        visual(key="vïs [1]", kind="matrix", title="Título 'x' ]", bindings=b)])])
    rdir = report_dir(tmp_path)
    written = compile_report(spec, rdir, MODEL_DIR)
    [pf] = page_files(rdir)
    assert load(pf)["displayName"] == "Página 'uno' [1] 売上"
    [vf] = visual_files(rdir)
    proj = projections(load(vf))
    rows = [(p["field"]["Column"]["Expression"]["SourceRef"]["Entity"], p["field"]["Column"]["Property"])
            for p in proj["Rows"]]
    assert rows == [(DIM, "Région [x]"), (FACT, "CustomerID")]
    m = proj["Values"][0]["field"]["Measure"]
    assert (m["Expression"]["SourceRef"]["Entity"], m["Property"]) == (FACT, "Margin % ]x'")
    assert "売上" in pf.read_text(encoding="utf-8")  # non-ASCII kept literally (no \u escapes)
    for p in written:
        schema_validate(p)


def test_all_kinds_schema_valid(tmp_path, schema_validate):
    d, m = col_ref(DIM, "Région [x]"), measure_ref("Total")
    vis = [visual(key=f"v{i}", kind=k, bindings={"category": [d], "values": [m]},
                  box=Box(x=i * 5, y=0, width=100, height=100))
           for i, k in enumerate(sorted(VISUAL_KIND_MAP))]
    vis.append(visual(key="ph", kind="sankey_diagram", placeholder=True))
    spec = make_spec([PageSpec(key="p", name="All", visuals=vis)])
    rdir = report_dir(tmp_path)
    written = compile_report(spec, rdir, MODEL_DIR)
    assert len(visual_files(rdir)) == len(vis)
    for p in written:
        schema_validate(p)


def test_no_spec_flags_written(tmp_path):
    spec = make_spec([PageSpec(key="p1", name="P", visuals=[visual()])],
                     flags=["SECRET-NOTE password=hunter2"])
    rdir = report_dir(tmp_path)
    compile_report(spec, rdir, MODEL_DIR)
    for raw in read_tree(rdir).values():
        assert b"hunter2" not in raw and b"SECRET-NOTE" not in raw
        assert b"example.invalid" not in raw


def test_report_json_has_no_theme_reference(tmp_path, schema_validate):
    rdir = report_dir(tmp_path)
    compile_report(make_spec([PageSpec(key="p1", name="P", visuals=[visual()])]), rdir, MODEL_DIR)
    rep = load(rdir / "definition" / "report.json")
    assert rep["themeCollection"] == {}
    assert "resourcePackages" not in rep
    raw = (rdir / "definition" / "report.json").read_text(encoding="utf-8")
    assert "baseTheme" not in raw and "SharedResources" not in raw
    assert not (rdir / "StaticResources").exists()
    schema_validate(rdir / "definition" / "report.json")


def test_schema_urls_share_version_constants():
    from mstr2pbi.compile import pbir
    assert pbir.REPORT_SCHEMA.endswith(f"/report/{pbir.REPORT_SCHEMA_VERSION}/schema.json")
    assert pbir.PAGE_SCHEMA.endswith(f"/page/{pbir.PAGE_SCHEMA_VERSION}/schema.json")
    assert pbir.VISUAL_SCHEMA.endswith(f"/visualContainer/{pbir.VISUAL_SCHEMA_VERSION}/schema.json")
