"""Tests for the TMDL semantic model compiler (Task 6).

Golden files live in tests/golden/model/. To regenerate after an intentional change:
``MSTR2PBI_REGEN_GOLDEN=1 .venv/bin/python -m pytest tests/test_tmdl.py`` and review the diff.
"""
import json
import os
import re
from pathlib import Path

import pytest

from mstr2pbi.compile.tmdl import (
    compile_semantic_model, m_string, quote_tmdl_name, safe_file_stem, tmdl_data_type,
)
from mstr2pbi.models import (
    Box, ColumnSpec, MeasureSpec, PageSpec, RelationshipSpec, ReportSpec, TableSpec,
    VisualSpec, col_ref, measure_ref,
)

GOLDEN = Path(__file__).parent / "golden" / "model"
FACT = "O'Brien Sales [EU]"


def golden_spec() -> ReportSpec:
    customer = TableSpec(name="Customer", role="dimension", columns=[
        ColumnSpec(name="CustomerID", data_type="int(11)", source_column="customer_id"),
        ColumnSpec(name="Customer Name", data_type="varchar(100)", source_column="customer_name"),
        ColumnSpec(name="Région", data_type="varchar(50)", source_column="région"),
    ])
    fact = TableSpec(name=FACT, role="fact", columns=[
        ColumnSpec(name="CustomerID", data_type="int(11)", source_column="customer_id"),
        ColumnSpec(name="Amount", data_type="decimal(10,2)", source_column="amount"),
        ColumnSpec(name="Order Date", data_type="datetime", source_column="order date"),
        ColumnSpec(name="Is Return", data_type="tinyint(1)", source_column="is_return"),
        ColumnSpec(name='Note "x"', data_type="text", source_column='note "x"'),
    ])
    flat = TableSpec(name="Flat.Report", role="flat", columns=[
        ColumnSpec(name="Region", data_type="varchar(20)", source_column="region"),
        ColumnSpec(name="Units", data_type="bigint", source_column="units"),
    ])
    measures = [
        MeasureSpec(name="Total Amount", table=FACT, dax=f"SUM({col_ref(FACT, 'Amount')})",
                    source_mstr_id="M1"),
        MeasureSpec(name="Margin %", table=FACT,
                    dax=f"DIVIDE([Total Amount], COUNTROWS('{FACT.replace(chr(39), chr(39) * 2)}'))",
                    source_mstr_id="M2", flagged=True),
        MeasureSpec(name="Amount YTD", table=FACT,
                    dax="VAR d = MAX('O''Brien Sales [EU]'[Order Date])\r\n"
                        "RETURN\r\n    TOTALYTD([Total Amount], 'O''Brien Sales [EU]'[Order Date])",
                    source_mstr_id="M3"),
    ]
    rel = RelationshipSpec(from_table=FACT, from_column="CustomerID",
                           to_table="Customer", to_column="CustomerID")
    box = Box(x=0, y=0, width=10, height=10)
    page = PageSpec(key="p1", name="P", visuals=[VisualSpec(
        key="v1", kind="bar", title="t", position=box,
        bindings={"values": [measure_ref("Total Amount")], "axis": [col_ref("Customer", "Région")]})])
    return ReportSpec(name="Sales Demo", mysql_host="db.example.com:3306", mysql_database="sales_mart",
                      tables=[customer, fact, flat], relationships=[rel], measures=measures,
                      pages=[page], flags=["note: reviewed"])


def flat_spec(**over) -> ReportSpec:
    base = dict(name="Flat", mysql_host="h", mysql_database="d", tables=[
        TableSpec(name="Everything", role="flat", columns=[
            ColumnSpec(name="Region", data_type="varchar(10)", source_column="region"),
            ColumnSpec(name="Amount", data_type="double", source_column="amount")])],
        measures=[MeasureSpec(name="Total", table="Everything",
                              dax=f"SUM({col_ref('Everything', 'Amount')})")])
    base.update(over)
    return ReportSpec(**base)


def read_tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def check_tmdl_syntax(text: str) -> None:
    """Light structural self-check (Task 8 owns the real validator)."""
    assert not text.startswith("﻿"), "BOM"
    assert "\r" not in text, "CR line ending"
    assert text.endswith("\n")
    fence = False
    prev_depth = 0
    for n, line in enumerate(text.split("\n"), 1):
        if line.strip() == "":
            assert line == "", f"line {n}: whitespace-only line"
            continue
        if "```" in line:
            fence = not fence if line.count("```") == 1 else fence
        indent = len(line) - len(line.lstrip("\t"))
        assert not line[indent:].startswith(" ") or indent >= 3, f"line {n}: space indentation"
        assert line == line.rstrip() or fence, f"line {n}: trailing whitespace"
        if indent == 0:
            assert re.match(r"(database|model|table|relationship|ref table|annotation)\b", line), line
        assert indent <= max(prev_depth + 2, 4), f"line {n}: indentation jump"
        prev_depth = indent
    assert not fence, "unterminated ``` block"


# ---------------------------------------------------------------- quoting
@pytest.mark.parametrize("name,expected", [
    ("plain", "plain"),
    ("Order Date", "'Order Date'"),
    ("O'Brien", "'O''Brien'"),
    ("Région", "Région"),
    ("売上", "売上"),
    ("Flat.Report", "'Flat.Report'"),
    ("a=b", "'a=b'"),
    ("a:b", "'a:b'"),
    ("Margin %", "'Margin %'"),
    ("Sales [EU]", "'Sales [EU]'"),
    ('Note "x"', "'Note \"x\"'"),
    ("my-table", "'my-table'"),
    ("1st", "'1st'"),
    ("snake_case9", "snake_case9"),
])
def test_quote_tmdl_name_cases(name, expected):
    assert quote_tmdl_name(name) == expected


@pytest.mark.parametrize("bad", ["", "a\nb", "a\rb", "a\tb"])
def test_quote_tmdl_name_rejects_unrepresentable(bad):
    with pytest.raises(ValueError):
        quote_tmdl_name(bad)


def test_m_string_escaping():
    assert m_string("plain") == '"plain"'
    assert m_string('a"b') == '"a""b"'
    assert m_string("Région") == '"Région"'
    assert m_string("x#(y") == '"x#(#)(y"'
    assert m_string("a\nb\tc") == '"a#(lf)b#(tab)c"'


# ---------------------------------------------------------------- golden
def test_table_file_contains_columns_measures_and_partition(tmp_path):
    out = tmp_path / "Sales Demo.SemanticModel"
    paths = compile_semantic_model(golden_spec(), out)
    produced = read_tree(out)
    assert sorted(p.relative_to(out).as_posix() for p in paths) == sorted(produced)
    if os.environ.get("MSTR2PBI_REGEN_GOLDEN"):
        for rel, data in produced.items():
            (GOLDEN / rel).parent.mkdir(parents=True, exist_ok=True)
            (GOLDEN / rel).write_bytes(data)
    assert produced == read_tree(GOLDEN)
    fact = produced["definition/tables/O'Brien Sales [EU].tmdl"].decode("utf-8")
    assert fact.startswith("table 'O''Brien Sales [EU]'\n")
    for needle in ["\tcolumn 'Order Date'\n", "\t\tdataType: dateTime\n",
                   "\t\tsourceColumn: order date\n", "\tmeasure 'Total Amount' = SUM(",
                   "\tpartition 'O''Brien Sales [EU]' = m\n", "\t\tmode: import\n",
                   'MySQL.Database("db.example.com:3306", "sales_mart", [ReturnSingleDatabase=true])',
                   '{[Schema="sales_mart",Item="O\'Brien Sales [EU]"]}[Data]']:
        assert needle in fact
    for rel, data in produced.items():
        if rel.endswith(".tmdl"):
            check_tmdl_syntax(data.decode("utf-8"))


def test_output_is_deterministic(tmp_path):
    compile_semantic_model(golden_spec(), tmp_path / "a")
    compile_semantic_model(golden_spec(), tmp_path / "b")
    assert read_tree(tmp_path / "a") == read_tree(tmp_path / "b")


def test_recompile_removes_stale_table_files(tmp_path):
    compile_semantic_model(golden_spec(), tmp_path)
    compile_semantic_model(flat_spec(), tmp_path)
    assert sorted(p.name for p in (tmp_path / "definition" / "tables").iterdir()) == ["Everything.tmdl"]


def test_pbism_and_database_files(tmp_path):
    compile_semantic_model(flat_spec(), tmp_path)
    pbism = json.loads((tmp_path / "definition.pbism").read_text("utf-8"))
    assert pbism["version"] == "4.2"
    assert pbism["$schema"].endswith("/semanticModel/definitionProperties/1.0.0/schema.json")
    assert (tmp_path / "definition" / "database.tmdl").read_text("utf-8") == \
        "database\n\tcompatibilityLevel: 1567\n"
    model = (tmp_path / "definition" / "model.tmdl").read_text("utf-8")
    assert model.startswith("model Model\n\tculture: en-US\n")
    assert "\nref table Everything\n" in model


# ---------------------------------------------------------------- relationships
def test_relationship_emitted_only_for_declared_relationships(tmp_path):
    compile_semantic_model(golden_spec(), tmp_path)
    text = (tmp_path / "definition" / "relationships.tmdl").read_text("utf-8")
    assert text.count("relationship ") == 1
    assert "\tfromColumn: 'O''Brien Sales [EU]'.CustomerID\n" in text
    assert "\ttoColumn: Customer.CustomerID\n" in text
    assert "Cardinality" not in text  # many_to_one is the TOM default


@pytest.mark.parametrize("card,lines", [
    ("one_to_one", ["\tfromCardinality: one\n"]),
    ("many_to_many", ["\ttoCardinality: many\n"]),
])
def test_relationship_cardinality(tmp_path, card, lines):
    spec = golden_spec()
    spec.relationships[0].cardinality = card
    compile_semantic_model(spec, tmp_path)
    text = (tmp_path / "definition" / "relationships.tmdl").read_text("utf-8")
    for line in lines:
        assert line in text


def test_flat_table_role_has_no_relationships(tmp_path):
    paths = compile_semantic_model(flat_spec(), tmp_path)
    assert not (tmp_path / "definition" / "relationships.tmdl").exists()
    for p in paths:
        assert "relationship" not in p.read_text("utf-8")


# ---------------------------------------------------------------- secrets / flags
def test_no_credentials_in_output(tmp_path):
    secret = "hunter2-S3cr3t!"
    spec = flat_spec(flags=[f"password={secret}", f"mysql user root pwd {secret}"])
    spec.measures[0].source_mstr_id = f"pw:{secret}"
    paths = compile_semantic_model(spec, tmp_path)
    for p in paths:
        text = p.read_text("utf-8")
        assert secret not in text
        assert "password" not in text.lower()


def test_host_with_embedded_credentials_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="credentials"):
        compile_semantic_model(flat_spec(mysql_host="root:pw@db.example.com"), tmp_path)


def test_flagged_measure_gets_description_annotation(tmp_path):
    compile_semantic_model(golden_spec(), tmp_path)
    text = (tmp_path / "definition" / "tables" / "O'Brien Sales [EU].tmdl").read_text("utf-8")
    assert re.search(r"\t/// NEEDS REVIEW[^\n]*\n\tmeasure 'Margin %' = ", text)
    block = text.split("measure 'Margin %'")[1].split("\n\n")[0]
    assert "\t\tannotation MSTR2PBI_NeedsReview = true" in block
    unflagged = text.split("measure 'Total Amount'")[0].rsplit("\n\n", 1)[-1]
    assert "///" not in unflagged


def test_multiline_dax_uses_indented_block(tmp_path):
    compile_semantic_model(golden_spec(), tmp_path)
    text = (tmp_path / "definition" / "tables" / "O'Brien Sales [EU].tmdl").read_text("utf-8")
    assert ("\tmeasure 'Amount YTD' =\n"
            "\t\t\tVAR d = MAX('O''Brien Sales [EU]'[Order Date])\n"
            "\t\t\tRETURN\n"
            "\t\t\t    TOTALYTD([Total Amount], 'O''Brien Sales [EU]'[Order Date])\n") in text


def test_dax_with_trailing_whitespace_or_blank_lines_uses_backtick_fence(tmp_path):
    spec = flat_spec()
    spec.measures[0].dax = "VAR x = 1   \n\nRETURN x"
    compile_semantic_model(spec, tmp_path)
    text = (tmp_path / "definition" / "tables" / "Everything.tmdl").read_text("utf-8")
    assert "\tmeasure Total = ```\n\t\t\tVAR x = 1   \n\n\t\t\tRETURN x\n\t\t\t```\n" in text


# ---------------------------------------------------------------- file names
def test_safe_file_stem_sanitizes_and_avoids_collisions():
    used: set[str] = set()
    assert safe_file_stem("Orders", used) == "Orders"
    assert safe_file_stem("orders", used) == "orders_2"  # case-insensitive filesystems
    assert safe_file_stem('a/b\\c:d*e?f"g<h>i|j', used) == "a_b_c_d_e_f_g_h_i_j"
    assert safe_file_stem("CON", used) == "_CON"
    assert safe_file_stem("trailing. ", used) == "trailing"
    assert safe_file_stem("Région 売上", used) == "Région 売上"
    assert safe_file_stem("a/b", used) == "a_b"
    assert safe_file_stem("a?b", used) == "a_b_2"
    assert safe_file_stem("A_B", used) == "A_B_3"
    assert safe_file_stem("...", used) == "_"
    assert safe_file_stem("x" * 300, used) == "x" * 100


def test_colliding_table_names_get_distinct_files(tmp_path):
    spec = ReportSpec(name="x", mysql_host="h", mysql_database="d", tables=[
        TableSpec(name="a/b", role="flat", columns=[ColumnSpec(name="c", data_type="int", source_column="c")]),
        TableSpec(name="a:b", role="flat", columns=[ColumnSpec(name="c", data_type="int", source_column="c")]),
    ])
    compile_semantic_model(spec, tmp_path)
    files = sorted(p.name for p in (tmp_path / "definition" / "tables").iterdir())
    assert files == ["a_b.tmdl", "a_b_2.tmdl"]
    assert (tmp_path / "definition/tables/a_b_2.tmdl").read_text("utf-8").startswith("table 'a:b'\n")


def test_duplicate_table_names_rejected(tmp_path):
    t = TableSpec(name="T", role="flat", columns=[ColumnSpec(name="c", data_type="int", source_column="c")])
    t2 = TableSpec(name="t", role="flat", columns=[ColumnSpec(name="c", data_type="int", source_column="c")])
    with pytest.raises(ValueError, match="duplicate"):
        compile_semantic_model(ReportSpec(name="x", mysql_host="h", mysql_database="d", tables=[t, t2]), tmp_path)


# ---------------------------------------------------------------- data types
@pytest.mark.parametrize("src,expected", [
    ("int(11)", "int64"), ("INT UNSIGNED", "int64"), ("bigint(20) unsigned", "int64"),
    ("smallint", "int64"), ("mediumint", "int64"), ("tinyint(4)", "int64"), ("year", "int64"),
    ("integer", "int64"), ("int64", "int64"),
    ("tinyint(1)", "boolean"), ("bool", "boolean"), ("boolean", "boolean"), ("bit(1)", "boolean"),
    ("decimal(10,2)", "double"), ("numeric", "double"), ("float", "double"), ("double", "double"),
    ("real", "double"), ("number", "double"),
    ("currency", "decimal"), ("fixed_decimal", "decimal"),
    ("date", "dateTime"), ("datetime", "dateTime"), ("timestamp", "dateTime"), ("time", "dateTime"),
    ("varchar(255)", "string"), ("char(2)", "string"), ("text", "string"), ("longtext", "string"),
    ("enum('a','b')", "string"), ("json", "string"), ("string", "string"),
    ("blob", "string"), ("varbinary(16)", "string"), ("geometry", "string"), ("weird", "string"),
])
def test_data_type_mapping(src, expected):
    assert tmdl_data_type(src) == expected


def test_binary_column_gets_fallback_comment(tmp_path):
    spec = flat_spec()
    spec.tables[0].columns.append(ColumnSpec(name="Blob", data_type="blob", source_column="blob"))
    compile_semantic_model(spec, tmp_path)
    text = (tmp_path / "definition" / "tables" / "Everything.tmdl").read_text("utf-8")
    assert "\t/// Source type blob not supported; loaded as string\n\tcolumn Blob\n" in text
    assert 'Binary.ToText(_, BinaryEncoding.Base64)' in text and '{"blob", ' in text
