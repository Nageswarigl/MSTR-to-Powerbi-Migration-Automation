import pytest
from pydantic import ValidationError

from mstr2pbi.models import (
    Box, ColumnRef, ColumnSpec, MeasureSpec, Mapping, PageSpec, ReportSpec,
    TableSpec, VisualSpec, col_ref, measure_ref, parse_ref, read_json, write_json,
)


def make_spec(**over):
    box = Box(x=0, y=0, width=100, height=50)
    base = dict(
        name="Sales", mysql_host="h", mysql_database="d",
        tables=[TableSpec(name="Orders", role="fact",
                          columns=[ColumnSpec(name="Amount", data_type="decimal", source_column="amount")])],
        measures=[MeasureSpec(name="Total", table="Orders", dax="SUM(Orders[Amount])",
                              source_mstr_id="m1", flagged=False)],
        pages=[PageSpec(key="p1", name="P1", visuals=[
            VisualSpec(key="v1", kind="bar", title="T",
                       bindings={"values": [measure_ref("Total")], "axis": [col_ref("Orders", "Amount")]},
                       position=box, placeholder=False)])],
    )
    base.update(over)
    return ReportSpec(**base)


def test_reportspec_roundtrip_json(tmp_path):
    spec = make_spec()
    p = tmp_path / "spec.json"
    write_json(spec, p)
    assert read_json(ReportSpec, p) == spec


def test_mapping_requires_evidence_when_not_flagged_low():
    mysql = ColumnRef(table="t", column="c")
    with pytest.raises(ValidationError):
        Mapping(mstr_id="a", mstr_name="A", mysql=mysql, confidence="high", evidence=[], flags=[])
    with pytest.raises(ValidationError):
        Mapping(mstr_id="a", mstr_name="A", mysql=mysql, confidence="low", evidence=[], flags=[])
    Mapping(mstr_id="a", mstr_name="A", mysql=mysql, confidence="low", evidence=[], flags=["guess"])
    Mapping(mstr_id="a", mstr_name="A", mysql=mysql, confidence="high", evidence=["x"], flags=[])
    Mapping(mstr_id="a", mstr_name="A", confidence="low", evidence=[], flags=[])


def test_spec_rejects_measure_on_unknown_table():
    with pytest.raises(ValidationError):
        make_spec(measures=[MeasureSpec(name="M", table="Nope", dax="1", source_mstr_id="x", flagged=False)])


def test_visual_binding_must_reference_declared_column_or_measure():
    box = Box(x=0, y=0, width=1, height=1)
    def pages(refs, placeholder=False):
        return [PageSpec(key="p", name="P", visuals=[VisualSpec(
            key="v", kind="bar", title="t", bindings={"values": refs}, position=box, placeholder=placeholder)])]
    for bad in ([col_ref("Orders", "Nope")], [measure_ref("Missing")], ["garbage"]):
        with pytest.raises(ValidationError):
            make_spec(pages=pages(bad))
    make_spec(pages=pages([col_ref("Orders", "Nope")], placeholder=True))


NAMES = ["Plain", "with space", "a[b", "x]", "y]]", "[z]", "it's", 'say "hi"', "Région", "売上", "a'[b]'"]


@pytest.mark.parametrize("t", NAMES)
@pytest.mark.parametrize("c", NAMES)
def test_ref_helpers_roundtrip(t, c):
    assert parse_ref(col_ref(t, c)) == (t, c)
    assert parse_ref(measure_ref(c)) == (None, c)


def test_bracketed_and_unicode_names_validate_and_json_roundtrip(tmp_path):
    box = Box(x=0, y=0, width=1, height=1)
    spec = ReportSpec(
        name="R", mysql_host="h", mysql_database="d",
        tables=[TableSpec(name="Vente's [Région]", role="fact",
                          columns=[ColumnSpec(name="Amount [USD]", data_type="decimal", source_column="a"),
                                   ColumnSpec(name="売上", data_type="int", source_column="u")])],
        measures=[MeasureSpec(name="Sales [YTD]", table="Vente's [Région]", dax="1")],
        pages=[PageSpec(key="p", name="P", visuals=[VisualSpec(
            key="v", kind="bar", title="t", position=box,
            bindings={"axis": [col_ref("Vente's [Région]", "Amount [USD]"),
                               col_ref("Vente's [Région]", "売上")],
                      "values": [measure_ref("Sales [YTD]")]})])],
    )
    p = tmp_path / "s.json"
    write_json(spec, p)
    assert "売上" in p.read_text(encoding="utf-8")
    assert read_json(ReportSpec, p) == spec
