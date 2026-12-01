import pytest
from pydantic import ValidationError

from mstr2pbi.models import (
    Box, ColumnRef, ColumnSpec, MeasureSpec, Mapping, PageSpec, ReportSpec,
    TableSpec, VisualSpec, read_json, write_json,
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
                       bindings={"values": ["[Total]"], "axis": ["Orders[Amount]"]},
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
    for bad in (["Orders[Nope]"], ["[Missing]"], ["garbage"]):
        with pytest.raises(ValidationError):
            make_spec(pages=pages(bad))
    make_spec(pages=pages(["Orders[Nope]"], placeholder=True))
