"""Tests for PBIP assembly (Task 7)."""
import json
from pathlib import Path

from mstr2pbi.compile.pbip import compile_pbip
from mstr2pbi.models import Box, PageSpec, VisualSpec, col_ref, measure_ref

from test_pbir import DIM, make_spec


def spec(name="Sales Demo", **over):
    v = VisualSpec(key="v1", kind="bar", title="t", position=Box(x=0, y=0, width=100, height=100),
                   bindings={"category": [col_ref(DIM, "Région [x]")], "values": [measure_ref("Total")]})
    return make_spec([PageSpec(key="p1", name="P", visuals=[v])], name=name, **over)


def load(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_pbip_references_report_and_model_relative(tmp_path):
    pbip = compile_pbip(spec(), tmp_path)
    assert pbip == tmp_path / "Sales Demo.pbip"
    doc = load(pbip)
    assert doc["artifacts"] == [{"report": {"path": "Sales Demo.Report"}}]
    report_dir = pbip.parent / doc["artifacts"][0]["report"]["path"]
    assert (report_dir / "definition.pbir").is_file()
    model_rel = load(report_dir / "definition.pbir")["datasetReference"]["byPath"]["path"]
    assert model_rel == "../Sales Demo.SemanticModel"
    assert not Path(model_rel).is_absolute()
    model_dir = (report_dir / model_rel).resolve()
    assert model_dir == (tmp_path / "Sales Demo.SemanticModel").resolve()
    assert (model_dir / "definition.pbism").is_file()
    assert (model_dir / "definition" / "model.tmdl").is_file()


def test_pbip_all_json_schema_valid(tmp_path, schema_validate):
    compile_pbip(spec(), tmp_path)
    files = [p for p in tmp_path.rglob("*") if p.is_file()
             and (p.suffix in (".json", ".pbip", ".pbir", ".pbism") or p.name == ".platform")]
    assert len(files) >= 9
    for p in files:
        schema_validate(p)


def test_platform_files_display_name_and_stable_ids(tmp_path):
    compile_pbip(spec(), tmp_path / "a")
    compile_pbip(spec(), tmp_path / "b")
    rep = load(tmp_path / "a" / "Sales Demo.Report" / ".platform")
    mod = load(tmp_path / "a" / "Sales Demo.SemanticModel" / ".platform")
    assert rep["metadata"] == {"type": "Report", "displayName": "Sales Demo"}
    assert mod["metadata"] == {"type": "SemanticModel", "displayName": "Sales Demo"}
    assert rep["config"]["logicalId"] != mod["config"]["logicalId"]
    assert tree(tmp_path / "a") == tree(tmp_path / "b")


def test_name_sanitised_for_filesystem_display_name_kept(tmp_path):
    name = 'Q1: "Sales"/Région?'
    pbip = compile_pbip(spec(name=name), tmp_path)
    stem = pbip.stem
    assert all(ch not in stem for ch in ':"/?')
    assert "Région" in stem
    doc = load(pbip)
    assert doc["artifacts"][0]["report"]["path"] == f"{stem}.Report"
    assert load(tmp_path / f"{stem}.Report" / "definition.pbir")["datasetReference"]["byPath"][
        "path"] == f"../{stem}.SemanticModel"
    assert load(tmp_path / f"{stem}.Report" / ".platform")["metadata"]["displayName"] == name


def test_pbip_deterministic_and_recompile_clean(tmp_path):
    compile_pbip(spec(), tmp_path / "a")
    compile_pbip(spec(), tmp_path / "b")
    compile_pbip(spec(), tmp_path / "b")
    assert tree(tmp_path / "a") == tree(tmp_path / "b")
    for raw in tree(tmp_path / "a").values():
        assert b"\r" not in raw and not raw.startswith(b"\xef\xbb\xbf")
