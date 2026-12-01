import os

import pytest

from mstr2pbi import overrides as ov
from mstr2pbi.models import ColumnRef, Mapping
from mstr2pbi.overrides import (
    OverrideEntry,
    apply_overrides,
    load_overrides,
    save_override,
)


def _guess(mstr_id="A1", name="Revenue", **kw):
    base = dict(
        mstr_id=mstr_id,
        mstr_name=name,
        snowflake=ColumnRef(table="SF", column="REV"),
        mysql=ColumnRef(table="guess_t", column="guess_c"),
        confidence="low",
        evidence=["agent guess"],
        flags=["needs review"],
    )
    base.update(kw)
    return Mapping(**base)


def test_missing_file_is_empty(tmp_path):
    assert load_overrides(tmp_path / "nope.yaml") == {}


def test_override_wins_over_agent_guess():
    m = _guess()
    out = apply_overrides(
        [m], {"A1": OverrideEntry(mysql_table="t", mysql_column="c", note="per Bob")}
    )
    r = out[0]
    assert r.mysql == ColumnRef(table="t", column="c")
    assert r.confidence == "high"
    assert r.evidence == ["user override", "per Bob"]
    assert r.snowflake == ColumnRef(table="SF", column="REV")
    assert r.flags == ["needs review"]


def test_override_without_note_evidence():
    out = apply_overrides([_guess()], {"A1": OverrideEntry(mysql_table="t", mysql_column="c")})
    assert out[0].evidence == ["user override"]


def test_id_beats_name_and_name_matches():
    e_id = OverrideEntry(mysql_table="by_id", mysql_column="x")
    e_name = OverrideEntry(mysql_table="by_name", mysql_column="y")
    out = apply_overrides([_guess()], {"Revenue": e_name, "A1": e_id})
    assert out[0].mysql.table == "by_id"
    out = apply_overrides([_guess()], {"Revenue": e_name})
    assert out[0].mysql.table == "by_name"


def test_unmatched_passthrough_and_inputs_not_mutated():
    a, b = _guess("A1", "Revenue"), _guess("B2", "Other")
    before = (a.model_dump(), b.model_dump())
    out = apply_overrides([a, b], {"A1": OverrideEntry(mysql_table="t", mysql_column="c")})
    assert (a.model_dump(), b.model_dump()) == before
    assert out[0] is not a and out[0].mysql.table == "t"
    assert out[1].model_dump() == b.model_dump()
    out[1].evidence.append("zzz")
    assert b.evidence == ["agent guess"]


def test_save_override_appends_without_losing_entries(tmp_path):
    p = tmp_path / "sub" / "overrides.yaml"
    p.parent.mkdir()
    p.write_text(
        "# my header\nRevenue:  # why\n  mysql_table: t1\n  mysql_column: c1\n\n"
        "# second\nCost:\n  mysql_table: t2\n  mysql_column: c2\n  note: hi\n",
        encoding="utf-8",
    )
    save_override(p, "New", OverrideEntry(mysql_table="t3", mysql_column="c3"))
    text = p.read_text(encoding="utf-8")
    assert "# my header" in text and "# why" in text and "# second" in text
    assert text.index("Revenue") < text.index("Cost") < text.index("New")
    d = load_overrides(p)
    assert list(d) == ["Revenue", "Cost", "New"]
    assert d["Cost"].note == "hi" and d["New"].mysql_table == "t3"


def test_save_creates_parent_dirs(tmp_path):
    p = tmp_path / "a" / "b" / "o.yaml"
    save_override(p, "K", OverrideEntry(mysql_table="t", mysql_column="c"))
    assert load_overrides(p)["K"].mysql_column == "c"


def test_update_in_place_preserves_comments_and_order(tmp_path):
    p = tmp_path / "o.yaml"
    p.write_text(
        "# top\nA:\n  mysql_table: t1\n  mysql_column: c1\n  note: old\n"
        "# between\nB:\n  mysql_table: t2\n  mysql_column: c2\n# tail\n",
        encoding="utf-8",
    )
    save_override(p, "A", OverrideEntry(mysql_table="new_t", mysql_column="new_c"))
    text = p.read_text(encoding="utf-8")
    assert "# top" in text and "# between" in text and "# tail" in text
    d = load_overrides(p)
    assert list(d) == ["A", "B"]
    assert d["A"] == OverrideEntry(mysql_table="new_t", mysql_column="new_c")
    assert d["B"].mysql_table == "t2"
    assert text.count("A:") == 1 or text.count('"A":') == 1


def test_update_flow_style_entry(tmp_path):
    p = tmp_path / "o.yaml"
    p.write_text("A: {mysql_table: t, mysql_column: c}\nB:\n  mysql_table: x\n  mysql_column: y\n")
    save_override(p, "A", OverrideEntry(mysql_table="t9", mysql_column="c9"))
    d = load_overrides(p)
    assert d["A"].mysql_table == "t9" and d["B"].mysql_column == "y"


TRICKY = [
    "B94CD5C0834E941FC3C4A9A9E1344716",
    "1e5",
    "12345",
    "007",
    "yes",
    "null",
    "on",
    "~",
    "has space",
    "co:lon: here",
    "hash # tag",
    "#lead",
    "quo\"te and 'single'",
    "Ünï-çødé 日本語 😀",
    "back\\slash",
    "- dash",
    "{brace}",
    "multi\nline",
    "trail ",
]


@pytest.mark.parametrize("s", TRICKY)
def test_tricky_roundtrip(tmp_path, s):
    p = tmp_path / "o.yaml"
    save_override(p, "seed", OverrideEntry(mysql_table="t", mysql_column="c"))
    save_override(p, s, OverrideEntry(mysql_table=s, mysql_column=s, note=s))
    d = load_overrides(p)
    assert list(d) == ["seed", s]
    assert d[s] == OverrideEntry(mysql_table=s, mysql_column=s, note=s)
    # updating also works
    save_override(p, s, OverrideEntry(mysql_table="z", mysql_column=s))
    assert load_overrides(p)[s].mysql_table == "z"


def test_handwritten_unquoted_reserved_keys_load_as_strings(tmp_path):
    p = tmp_path / "o.yaml"
    p.write_text(
        "1e5:\n  mysql_table: 123\n  mysql_column: no\nyes:\n  mysql_table: t\n  mysql_column: c\n"
    )
    d = load_overrides(p)
    assert list(d) == ["1e5", "yes"]
    assert d["1e5"].mysql_table == "123" and d["1e5"].mysql_column == "no"


def test_two_sequential_saves_keep_both(tmp_path):
    p = tmp_path / "o.yaml"
    save_override(p, "one", OverrideEntry(mysql_table="t1", mysql_column="c1"))
    save_override(p, "two", OverrideEntry(mysql_table="t2", mysql_column="c2"))
    assert list(load_overrides(p)) == ["one", "two"]


def test_malformed_yaml_clear_error(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("A: [unclosed\nsecret_unrelated: 1\n")
    with pytest.raises(ValueError) as ei:
        load_overrides(p)
    assert "bad.yaml" in str(ei.value)
    assert "secret_unrelated" not in str(ei.value)


@pytest.mark.parametrize(
    "content,needle",
    [
        ("- a\n- b\n", "mapping"),
        ("K: just a string\n", "K"),
        ("K:\n  mysql_table: t\n", "mysql_column"),
        ("K:\n  mysql_table: t\n  mysql_column: c\n  bogus: SECRETVAL\n", "bogus"),
        ("K:\n  mysql_table: [a]\n  mysql_column: c\n", "mysql_table"),
    ],
)
def test_bad_shapes(tmp_path, content, needle):
    p = tmp_path / "o.yaml"
    p.write_text(content)
    with pytest.raises(ValueError) as ei:
        load_overrides(p)
    msg = str(ei.value)
    assert "o.yaml" in msg and needle in msg and "SECRETVAL" not in msg


def test_save_refuses_to_clobber_malformed_file(tmp_path):
    p = tmp_path / "o.yaml"
    p.write_text("A: [unclosed\n")
    with pytest.raises(ValueError):
        save_override(p, "B", OverrideEntry(mysql_table="t", mysql_column="c"))
    assert p.read_text() == "A: [unclosed\n"


def test_atomic_write_failure_leaves_original(tmp_path, monkeypatch):
    p = tmp_path / "o.yaml"
    save_override(p, "one", OverrideEntry(mysql_table="t1", mysql_column="c1"))
    original = p.read_bytes()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ov.os, "replace", boom)
    with pytest.raises(OSError):
        save_override(p, "two", OverrideEntry(mysql_table="t2", mysql_column="c2"))
    assert p.read_bytes() == original
    assert [f.name for f in tmp_path.iterdir()] == ["o.yaml"]
