"""Tests for the PBIP validator (Task 8)."""
import json
import re
import shutil
from pathlib import Path

import pytest

from mstr2pbi.compile.pbip import compile_pbip
from mstr2pbi.models import (
    Box, PageSpec, RelationshipSpec, VisualSpec, col_ref, measure_ref,
)
from mstr2pbi.validate import Issue, format_issues, validate_pbip

from test_pbir import BOX, DIM, FACT, make_spec, visual


def build(tmp_path: Path, pages=None, **over) -> Path:
    if pages is None:
        pages = [PageSpec(key="p1", name="Overview", visuals=[
            visual("v1"),
            visual("v2", kind="table", bindings={"values": [
                col_ref(DIM, "Région [x]"), col_ref(FACT, "Amount"), measure_ref("Margin % ]x'")]}),
            visual("v3", kind="sankey_diagram", placeholder=True),
        ])]
    over.setdefault("relationships", [RelationshipSpec(
        from_table=FACT, from_column="CustomerID", to_table=DIM, to_column="CustomerID")])
    return compile_pbip(make_spec(pages, **over), tmp_path)


def errors(issues):
    return [i for i in issues if i.severity == "error"]


def first(pbip: Path, pattern: str) -> Path:
    return sorted(pbip.parent.glob(pattern))[0]


def rewrite(path: Path, fn) -> None:
    path.write_text(fn(path.read_text(encoding="utf-8")), encoding="utf-8", newline="")


def table_file(pbip: Path, stem_part: str) -> Path:
    return first(pbip, f"*.SemanticModel/definition/tables/*{stem_part}*.tmdl")


def visual_files(pbip: Path):
    return sorted(pbip.parent.glob("*.Report/definition/pages/*/visuals/*/visual.json"))


def test_valid_pbip_has_no_errors(tmp_path):
    pbip = build(tmp_path)
    issues = validate_pbip(pbip)
    assert errors(issues) == [], format_issues(issues)


def test_sample_script_pbip_valid(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "build_sample", Path(__file__).resolve().parents[1] / "scripts" / "build_sample_pbip.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pbip = compile_pbip(mod.sample_spec(), tmp_path)
    assert errors(validate_pbip(pbip)) == []


def test_issues_sorted_and_deterministic(tmp_path):
    pbip = build(tmp_path)
    for v in visual_files(pbip):
        v.write_text("{bad", encoding="utf-8")
    a, b = validate_pbip(pbip), validate_pbip(pbip)
    assert a == b and a == sorted(a, key=lambda i: (i.path, i.message, i.severity))


def test_bad_visual_json_reports_path(tmp_path):
    pbip = build(tmp_path)
    v = visual_files(pbip)[0]
    v.write_text('{"name": "x", "visual": ', encoding="utf-8")
    errs = errors(validate_pbip(pbip))
    rel = v.relative_to(pbip.parent).as_posix()
    assert any(i.path == rel and "invalid JSON" in i.message for i in errs)


def test_visual_schema_violation_message(tmp_path):
    pbip = build(tmp_path)
    v = visual_files(pbip)[0]
    doc = json.loads(v.read_text(encoding="utf-8"))
    doc["position"]["x"] = "left"
    v.write_text(json.dumps(doc), encoding="utf-8")
    errs = errors(validate_pbip(pbip))
    rel = v.relative_to(pbip.parent).as_posix()
    assert any(i.path == rel and "schema violation at position/x" in i.message for i in errs)


def test_binding_to_missing_column_is_error(tmp_path):
    pbip = build(tmp_path)
    v = visual_files(pbip)[0]
    rewrite(v, lambda t: t.replace("Région [x]", "Nope"))
    errs = errors(validate_pbip(pbip))
    assert any("missing column" in i.message and "Nope" in i.message
               and i.path == v.relative_to(pbip.parent).as_posix() for i in errs)


def test_binding_to_missing_table_and_measure_is_error(tmp_path):
    pbip = build(tmp_path)
    v = visual_files(pbip)[0]
    rewrite(v, lambda t: t.replace('"Total"', '"Ghost"').replace("Clienté", "Absent"))
    msgs = [i.message for i in errors(validate_pbip(pbip))]
    assert any("missing measure" in m and "Ghost" in m for m in msgs)
    assert any("missing table" in m for m in msgs)


def test_broken_tmdl_indentation_is_error(tmp_path):
    pbip = build(tmp_path)
    t = table_file(pbip, "Brien")
    rewrite(t, lambda s: s.replace("\t\tdataType: double", "\t\t\t\tdataType: double", 1))
    errs = errors(validate_pbip(pbip))
    assert any(i.path.endswith(t.name) and "indentation" in i.message for i in errs)


def test_tmdl_space_indentation_is_error(tmp_path):
    pbip = build(tmp_path)
    t = table_file(pbip, "Brien")
    rewrite(t, lambda s: s.replace("\t\tdataType: double", "    dataType: double", 1))
    assert any("tabs only" in i.message for i in errors(validate_pbip(pbip)))


def test_tmdl_unknown_keyword_and_unquoted_name(tmp_path):
    pbip = build(tmp_path)
    t = table_file(pbip, "Brien")
    rewrite(t, lambda s: s.replace("\tcolumn Amount", "\tcolum Amount", 1))
    assert any("unknown keyword 'colum'" in i.message for i in errors(validate_pbip(pbip)))
    t2 = table_file(pbip, "Brien")
    rewrite(t2, lambda s: s.replace("\tcolum Amount", "\tcolumn My Amount", 1))
    assert any("must be quoted" in i.message for i in errors(validate_pbip(pbip)))


def test_tmdl_unclosed_quote_is_error(tmp_path):
    pbip = build(tmp_path)
    t = table_file(pbip, "Brien")
    rewrite(t, lambda s: s.replace("table 'O''Brien Sales [EU]'", "table 'O''Brien Sales [EU]", 1))
    assert any("unbalanced quote" in i.message for i in errors(validate_pbip(pbip)))


def test_tmdl_unclosed_fence_is_error(tmp_path):
    pbip = build(tmp_path)
    t = table_file(pbip, "Brien")
    rewrite(t, lambda s: s.replace("\t\tmode: import", "\t\tmode: import\n\t\tx = ```\n\t\t\tfoo", 1))
    assert any("unclosed ```" in i.message for i in errors(validate_pbip(pbip)))


def test_relationship_to_missing_table_and_column(tmp_path):
    pbip = build(tmp_path)
    rel = first(pbip, "*.SemanticModel/definition/relationships.tmdl")
    rewrite(rel, lambda s: s.replace("toColumn: " + "'Clienté \"VIP\"'", "toColumn: Ghost"))
    rewrite(rel, lambda s: s.replace("fromColumn: 'O''Brien Sales [EU]'.CustomerID",
                                     "fromColumn: 'O''Brien Sales [EU]'.Nope"))
    msgs = [i.message for i in errors(validate_pbip(pbip))]
    assert any("fromColumn references missing column" in m for m in msgs)
    rewrite(rel, lambda s: s.replace(".Nope", ".CustomerID").replace("Ghost.", "x."))
    rewrite(rel, lambda s: re.sub(r"toColumn: .*", "toColumn: Ghost.CustomerID", s))
    assert any("toColumn references missing table 'Ghost'" in i.message
               for i in errors(validate_pbip(pbip)))


def test_missing_referenced_folder(tmp_path):
    pbip = build(tmp_path)
    shutil.rmtree(first(pbip, "*.Report"))
    errs = errors(validate_pbip(pbip))
    assert any("report folder" in i.message and i.path == pbip.name for i in errs)


def test_missing_semantic_model_folder(tmp_path):
    pbip = build(tmp_path)
    shutil.rmtree(first(pbip, "*.SemanticModel"))
    errs = errors(validate_pbip(pbip))
    assert any("byPath" in i.message and i.path.endswith("definition.pbir") for i in errs)


def test_invalid_json_in_pbir(tmp_path):
    pbip = build(tmp_path)
    p = first(pbip, "*.Report/definition.pbir")
    p.write_bytes(b"\xff\xfe not json")
    assert any(i.path.endswith("definition.pbir") for i in errors(validate_pbip(pbip)))


def test_warnings_placeholder_empty_page_no_columns_needs_review(tmp_path):
    pages = [PageSpec(key="p1", name="Overview", visuals=[visual("v3", kind="sankey_diagram",
                                                                   placeholder=True)]),
             PageSpec(key="p2", name="Blank", visuals=[])]
    pbip = build(tmp_path, pages=pages)
    issues = validate_pbip(pbip)
    assert errors(issues) == [], format_issues(issues)
    warns = [i.message for i in issues if i.severity == "warning"]
    assert any("placeholder visual" in w for w in warns)
    assert any("page 'Blank' has no visuals" in w for w in warns)
    # table without columns -> warning
    rewrite(table_file(pbip, "Brien"), lambda s: re.sub(r"\tcolumn [^\n]*\n(\t\t[^\n]*\n)+", "", s))
    warns = [i.message for i in validate_pbip(pbip) if i.severity == "warning"]
    assert any("has no columns" in w for w in warns)


def test_needs_review_measure_warns(tmp_path):
    from mstr2pbi.models import MeasureSpec
    ms = [*make_spec([]).measures, MeasureSpec(name="Flag", table=FACT, dax="1", flagged=True)]
    pbip = build(tmp_path, measures=ms)
    assert any("needs-review" in i.message and "'Flag'" in i.message
               for i in validate_pbip(pbip) if i.severity == "warning")


def test_never_crashes_on_garbage(tmp_path):
    garbage = tmp_path / "garbage"
    garbage.mkdir()
    samples = {
        "a.pbip": b"\x00\x01\x02", "b.pbip": b"[]", "c.pbip": b'{"artifacts": 5}',
        "d.pbip": b'{"artifacts": [{"report": {"path": "../../etc"}}]}',
        "e.pbip": b'{"artifacts": [{"report": {"path": 7}}]}', "f.pbip": b"",
        "g.pbip": ("[" * 100000).encode(), "h.pbip": b'{"$schema": 3}',
        "i.pbip": b'{"$schema": "https://developer.microsoft.com/json-schemas/../x"}',
    }
    for name, data in samples.items():
        (garbage / name).write_bytes(data)
    (garbage / "dir.pbip").mkdir()
    for p in sorted(garbage.iterdir()) + [tmp_path / "missing.pbip", garbage]:
        issues = validate_pbip(p)
        assert issues and all(isinstance(i, Issue) for i in issues), p


def test_garbage_inside_real_pbip_never_crashes(tmp_path):
    pbip = build(tmp_path)
    for f in pbip.parent.rglob("*"):
        if f.is_file() and f.suffix in (".tmdl", ".json", ".pbir", ".pbism"):
            f.write_bytes(b"\x00\xff\xfe'''```\t\t\t\n  \n")
    issues = validate_pbip(pbip)
    assert errors(issues)


def test_issue_hashable_and_format():
    i = Issue("error", "a/b.json", "boom")
    assert {i: 1}[Issue("error", "a/b.json", "boom")] == 1
    assert i.to_dict() == {"severity": "error", "path": "a/b.json", "message": "boom"}
    text = format_issues([i, Issue("warning", "c", "meh")])
    assert text.splitlines() == ["ERROR a/b.json: boom", "WARNING c: meh", "1 error(s), 1 warning(s)"]
    assert format_issues([]) == "No issues found."


# ---------------------------------------------------------------- fix round 1
def set_pbir_path(pbip: Path, path: str) -> Path:
    p = first(pbip, "*.Report/definition.pbir")
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["datasetReference"]["byPath"]["path"] = path
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def test_out_of_root_bypath_relative_and_absolute(tmp_path):
    outside = tmp_path / "outside"
    (outside / "definition").mkdir(parents=True)
    (outside / "definition.pbism").write_text("{}", encoding="utf-8")
    (outside / "definition" / "secret.tmdl").write_text("table SECRET_TOKEN_XYZ\n", encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    pbip = build(proj)
    for path in ("../../outside", str(outside)):
        set_pbir_path(pbip, path)
        issues = validate_pbip(pbip)
        assert any("escapes the PBIP root" in i.message and i.path.endswith("definition.pbir")
                   for i in errors(issues))
        assert "SECRET_TOKEN_XYZ" not in format_issues(issues)


def test_out_of_root_report_path(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    pbip = build(proj)
    for path in ("/", "../../x", "../" + "proj.Report"):
        doc = json.loads(pbip.read_text(encoding="utf-8"))
        doc["artifacts"] = [{"report": {"path": path}}]
        pbip.write_text(json.dumps(doc), encoding="utf-8")
        assert any("escapes the PBIP root" in i.message for i in errors(validate_pbip(pbip)))


def test_symlink_escaping_root_is_error_and_not_read(tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text('{"$schema": "https://example.com/SECRET_VALUE"}', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    pbip = build(proj)
    v = visual_files(pbip)[0]
    v.unlink()
    v.symlink_to(secret)
    issues = validate_pbip(pbip)
    rel = v.relative_to(pbip.parent).as_posix()
    assert any(i.path == rel and "escapes the PBIP root" in i.message for i in errors(issues))
    assert "SECRET_VALUE" not in format_issues(issues)


def test_oversized_file_not_read(tmp_path, monkeypatch):
    import mstr2pbi.validate as val
    pbip = build(tmp_path)
    monkeypatch.setattr(val, "MAX_FILE_BYTES", 100)
    errs = errors(validate_pbip(pbip))
    assert any("file too large" in i.message for i in errs)


def test_too_many_files(tmp_path, monkeypatch):
    import mstr2pbi.validate as val
    pbip = build(tmp_path)
    monkeypatch.setattr(val, "MAX_FILES", 3)
    assert any("too many files" in i.message for i in errors(validate_pbip(pbip)))


@pytest.mark.parametrize("glob", [
    "*.pbip", "*.Report/definition.pbir", "*.SemanticModel/definition.pbism",
    "*.Report/.platform", "*.SemanticModel/.platform", "*.Report/definition/report.json",
    "*.Report/definition/version.json", "*.Report/definition/pages/pages.json",
    "*.Report/definition/pages/*/page.json", "*.Report/definition/pages/*/visuals/*/visual.json"])
def test_missing_schema_is_error(tmp_path, glob):
    pbip = build(tmp_path)
    p = sorted(pbip.parent.glob(glob))[0]
    doc = json.loads(p.read_text(encoding="utf-8"))
    del doc["$schema"]
    p.write_text(json.dumps(doc), encoding="utf-8")
    rel = p.relative_to(pbip.parent).as_posix()
    assert any(i.path == rel and i.message == "missing $schema" for i in errors(validate_pbip(pbip)))


def test_unvendored_microsoft_schema_version_is_error_other_host_warning(tmp_path):
    pbip = build(tmp_path)
    v = visual_files(pbip)[0]
    doc = json.loads(v.read_text(encoding="utf-8"))
    doc["$schema"] = doc["$schema"].replace("/2.9.0/", "/9.9.9/")
    v.write_text(json.dumps(doc), encoding="utf-8")
    rel = v.relative_to(pbip.parent).as_posix()
    assert any(i.path == rel and "not a vendored schema" in i.message for i in errors(validate_pbip(pbip)))
    doc["$schema"] = "https://example.com/x.json"
    v.write_text(json.dumps(doc), encoding="utf-8")
    issues = validate_pbip(pbip)
    assert any(i.path == rel and i.severity == "warning" and "not a vendored" in i.message for i in issues)
    assert not any(i.path == rel for i in errors(issues))


def test_duplicate_table_column_measure_errors(tmp_path):
    pbip = build(tmp_path)
    model_dir = first(pbip, "*.SemanticModel/definition")
    t = table_file(pbip, "Brien")
    text = t.read_text(encoding="utf-8")
    # duplicate column, column named like a measure, duplicate measure
    t.write_text(text.replace("\tpartition", "\tcolumn Amount\n\t\tdataType: double\n\n"
                              "\tcolumn Total\n\t\tdataType: double\n\n\tmeasure Total = 1\n\n\tpartition", 1),
                 encoding="utf-8")
    msgs = [i.message for i in errors(validate_pbip(pbip))]
    assert any("duplicate column 'Amount'" in m for m in msgs)
    assert any("'Total' has the same name as a measure" in m or "measure 'Total' has the same name" in m
               for m in msgs)
    assert any("duplicate measure 'Total'" in m for m in msgs)
    # duplicate table (case-insensitive) in another file
    (model_dir / "tables" / "dup.tmdl").write_text("table o'x\n\tcolumn A\n", encoding="utf-8")
    (model_dir / "tables" / "dup2.tmdl").write_text("table 'O''BRIEN sales [eu]'\n\tcolumn A\n",
                                                    encoding="utf-8")
    assert any("duplicate table" in i.message for i in errors(validate_pbip(pbip)))


def test_duplicate_relationship_and_visual_name(tmp_path):
    pbip = build(tmp_path)
    rel = first(pbip, "*.SemanticModel/definition/relationships.tmdl")
    text = rel.read_text(encoding="utf-8")
    rel.write_text(text + "\n" + text.replace("relationship ", "relationship x-", 1), encoding="utf-8")
    assert any("duplicate relationship" in i.message for i in errors(validate_pbip(pbip)))
    vs = visual_files(pbip)
    d = json.loads(vs[1].read_text(encoding="utf-8"))
    d["name"] = json.loads(vs[0].read_text(encoding="utf-8"))["name"]
    vs[1].write_text(json.dumps(d), encoding="utf-8")
    assert any("duplicate visual name" in i.message for i in errors(validate_pbip(pbip)))


def _field(entity, prop, kind="Column"):
    return {kind: {"Expression": {"SourceRef": {"Entity": entity}}, "Property": prop}}


def test_bindings_outside_query_are_checked(tmp_path):
    pbip = build(tmp_path)
    v = visual_files(pbip)[0]
    doc = json.loads(v.read_text(encoding="utf-8"))
    doc["visual"].setdefault("objects", {})["dataPoint"] = [
        {"properties": {"fill": {"solid": {"color": {"expr": {"Aggregation": {
            "Expression": _field(FACT, "NoSuchCol"), "Function": 0}}}}}}}]
    doc["filterConfig"] = {"filters": [{"name": "f1", "field": _field(FACT, "FilterGhost"),
                                        "type": "Categorical"}]}
    v.write_text(json.dumps(doc), encoding="utf-8")
    page = sorted(pbip.parent.glob("*.Report/definition/pages/*/page.json"))[0]
    pdoc = json.loads(page.read_text(encoding="utf-8"))
    pdoc["filterConfig"] = {"filters": [{"name": "f2", "field": _field(DIM, "PageGhost"),
                                         "type": "Categorical"}]}
    page.write_text(json.dumps(pdoc), encoding="utf-8")
    issues = errors(validate_pbip(pbip))
    vrel = v.relative_to(pbip.parent).as_posix()
    assert any(i.path == vrel and "NoSuchCol" in i.message and "objects" in i.message for i in issues)
    assert any(i.path == vrel and "FilterGhost" in i.message and "filterConfig" in i.message for i in issues)
    assert any(i.path == page.relative_to(pbip.parent).as_posix() and "PageGhost" in i.message
               for i in issues)


def test_case_only_mismatch_is_warning(tmp_path):
    pbip = build(tmp_path)
    v = visual_files(pbip)[0]
    rewrite(v, lambda t: t.replace('"Total"', '"TOTAL"'))
    issues = validate_pbip(pbip)
    assert errors(issues) == [], format_issues(issues)
    assert any(i.severity == "warning" and "differs only in case: 'TOTAL' vs 'Total'" in i.message
               for i in issues)


def test_multiline_measure_does_not_swallow_annotation(tmp_path):
    from mstr2pbi.models import MeasureSpec
    ms = [*make_spec([]).measures,
          MeasureSpec(name="Flag", table=FACT, dax="VAR x = 1\nRETURN\n    x", flagged=True)]
    pbip = build(tmp_path, measures=ms)
    issues = validate_pbip(pbip)
    assert errors(issues) == [], format_issues(issues)
    assert any("needs-review" in i.message and "'Flag'" in i.message for i in issues)


def test_calculation_group_and_nested_expression_property(tmp_path):
    pbip = build(tmp_path)
    model_dir = first(pbip, "*.SemanticModel/definition")
    (model_dir / "tables" / "calc.tmdl").write_text(
        "table Calc\n\tcalculationGroup\n\t\tcalculationItem Current = SELECTEDMEASURE()\n"
        "\t\tcalculationItem Prior\n\t\t\texpression =\n\t\t\t\t\tCALCULATE(\n\t\t\t\t\t\tSELECTEDMEASURE())\n"
        "\t\t\tordinal: 1\n\n\tcolumn Name\n\t\tdataType: string\n", encoding="utf-8")
    issues = validate_pbip(pbip)
    assert errors(issues) == [], format_issues(issues)
