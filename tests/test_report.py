"""Tests for the REPORT.md renderer (Task 11)."""
import json
import re
from pathlib import Path

from mstr2pbi.compile.pbip import compile_pbip
from mstr2pbi.models import (
    Box, ColumnRef, Dossier, FieldRef, Mapping, Page, PageSpec, ReportSpec, Visual, VisualSpec,
    MeasureSpec, TableSpec, ColumnSpec, col_ref, measure_ref,
)
from mstr2pbi.report import render_report
from mstr2pbi.validate import validate_pbip

from test_pbir import DIM, FACT, make_spec, visual

SECRET = "S3cr3t-Passw0rd-XYZ"
SECTIONS = ["Summary", "Data gathered", "Mappings", "DAX translations", "Assumptions",
            "Unmapped/flagged items", "Implementation details", "Manual-verification checklist"]


def w(run: Path, name: str, obj) -> None:
    (run / name).write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def dossier() -> Dossier:
    amount = FieldRef(mstr_id="M1", name="Total", kind="metric", formula="Sum(Amount) | `x`")
    region = FieldRef(mstr_id="A1", name="Région", kind="attribute")
    return Dossier(id="D1", name="Sales | Dossier", pages=[
        Page(key="p1", name="Overview", visuals=[
            Visual(key="v1", name="Sales by region", mstr_type="vertical_bar",
                   rows=[region], metrics=[amount]),
            Visual(key="v2", name="Odd", mstr_type="network_graph")])])


def mappings() -> list[dict]:
    ms = [
        Mapping(mstr_id="A1", mstr_name="Région", mysql=ColumnRef(table=DIM, column="region"),
                confidence="high", evidence=["name match"]),
        Mapping(mstr_id="M1", mstr_name="Total", mysql=ColumnRef(table=FACT, column="amount"),
                confidence="medium", evidence=["lineage"]),
        Mapping(mstr_id="X9", mstr_name="Zed|Weird", mysql=ColumnRef(table=FACT, column="z"),
                confidence="low", flags=["guessed column"]),
        Mapping(mstr_id="X8", mstr_name="Gone", confidence="low", flags=["no target"]),
    ]
    return [m.model_dump(mode="json") for m in ms]


def build_spec(flag="assume flat schema") -> ReportSpec:
    spec = make_spec([PageSpec(key="p1", name="Overview", visuals=[
        visual("v1"), visual("v2", kind="table", title="Odd", placeholder=True, bindings={})])],
        flags=[flag])
    spec.measures[0] = spec.measures[0].model_copy(update={"flagged": True,
                                                          "source_mstr_id": "M1"})
    return spec


def make_run(tmp_path, notes=None, spec=None) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    w(run, "01_dossier.json", dossier().model_dump_json())
    w(run, "02_schemas.json", {"snowflake": {"S.V1": {"columns": [{"name": "a"}]}},
                               "mysql": {"database": "dm", "tables": [FACT, DIM],
                                         "columns": {FACT: [{"name": "x"}, {"name": "y"}]}}})
    w(run, "03_mapping.json", mappings())
    w(run, "04_spec.json", (spec or build_spec()).model_dump_json())
    if notes is not None:
        w(run, "report_notes.md", notes)
    return run


def text(run: Path) -> str:
    return render_report(run).read_text(encoding="utf-8")


def section(t: str, name: str) -> str:
    m = re.search(rf"^## {re.escape(name)}$(.*?)(?=^## |\Z)", t, re.S | re.M)
    assert m, name
    return m.group(1)


def test_every_flag_appears_in_report(tmp_path):
    t = text(make_run(tmp_path))
    flagged = section(t, "Unmapped/flagged items")
    for f in ["assume flat schema", "guessed column", "no target", "network_graph",
              "Margin % ]x'", "Gone"]:
        assert f.replace("[", "\\[").replace("]", "\\]") in flagged or f in flagged, f
    assert "Zed\\|Weird" in t


def test_low_confidence_mappings_listed_under_needs_review(tmp_path):
    t = text(make_run(tmp_path))
    maps = section(t, "Mappings")
    review = maps.split("### Needs review")[1].split("### All mappings")[0]
    assert "Zed\\|Weird" in review and "Gone" in review
    assert "Région" not in review
    assert maps.index("Needs review") < maps.index("All mappings")


def test_report_contains_checklist(tmp_path):
    run = make_run(tmp_path)
    compile_pbip(build_spec(), run / "pbip")
    t = text(run)
    for s in SECTIONS:
        assert f"\n## {s}\n" in t
    chk = section(t, "Manual-verification checklist")
    assert chk.count("- [ ]") >= 7
    for needle in ["MySQL Connector/NET", "Power BI Desktop 2.159", "credentials", "Refresh",
                   "placeholder", "MicroStrategy", "Publish", "pbip/Sales.pbip"]:
        assert needle in chk, needle


def test_report_never_contains_secret_values(tmp_path):
    notes = (f"password = {SECRET}\ntoken: abc123tokenvalue\n"
             "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END PRIVATE KEY-----\n"
             "mysql://bob:hunter2pw@host/db\nand the raw {s} appears".format(s=SECRET))
    run = make_run(tmp_path, notes=notes, spec=build_spec(flag=f"leaked {SECRET}"))
    t = render_report(run, secrets=[SECRET]).read_text(encoding="utf-8")
    for s in [SECRET, "abc123tokenvalue", "MIIEvQIBADANBg", "hunter2pw"]:
        assert s not in t
    assert "***" in t
    # patterns are scrubbed even without being told the secret
    t2 = text(run)
    for s in ["abc123tokenvalue", "MIIEvQIBADANBg", "hunter2pw"]:
        assert s not in t2


def test_deterministic_and_lf(tmp_path):
    run = make_run(tmp_path, notes="hello")
    a = render_report(run).read_bytes()
    b = render_report(run).read_bytes()
    assert a == b and b"\r" not in a and b.endswith(b"\n")
    assert not list(run.glob(".REPORT-*"))


def test_missing_and_malformed_artifacts_degrade(tmp_path):
    run = tmp_path / "r"
    run.mkdir()
    t = text(run)
    for s in SECTIONS:
        assert f"\n## {s}\n" in t
    for f in ["01_dossier.json", "02_schemas.json", "03_mapping.json", "04_spec.json"]:
        assert f"`{f}` is not available" in t
    w(run, "01_dossier.json", "{not json")
    w(run, "03_mapping.json", '{"a": 1}')
    w(run, "04_spec.json", '{"name": 1}')
    w(run, "02_schemas.json", "[1]")
    w(run, "validation.json", "garbage")
    t = text(run)
    assert "`01_dossier.json` is malformed" in t
    assert "`03_mapping.json` is malformed" in t
    assert "`04_spec.json` is malformed" in t
    assert "`02_schemas.json` is malformed" in t
    assert "`validation.json` is malformed" in t
    assert "Traceback" not in t


def test_markdown_injection_in_agent_notes(tmp_path):
    notes = ("# Top heading\n## Summary\n### x\n| a | b |\n`code` ``two`` ```three```\n"
             "<script>alert(1)</script>\n" + "A" * 50000 + "\n\n```\nunclosed fence")
    t = text(make_run(tmp_path, notes=notes))
    assert t.count("\n## Summary\n") == 1
    assert "<script>" not in t
    heads = [ln for ln in t.splitlines() if ln.startswith("#")]
    assert all(h.startswith(("# Migration", "## ", "### ")) for h in heads)
    assert len([h for h in heads if h.startswith("## ")]) == 8
    narrative = section(t, "Assumptions").split("### Agent narrative")[1]
    assert all(ln.startswith(">") or not ln.strip() or ln.startswith("The text")
               for ln in narrative.splitlines())
    assert "truncated" in narrative
    assert "\n## Unmapped/flagged items\n" in t


def test_table_cell_escaping(tmp_path):
    run = make_run(tmp_path)
    ms = mappings()
    ms[0]["evidence"] = ["line1\nline2 | pipe <b>x</b> \\"]
    w(run, "03_mapping.json", ms)
    t = text(run)
    row = next(ln for ln in t.splitlines() if "line1 line2" in ln and ln.startswith("| R"))
    assert "line1 line2 \\| pipe &lt;b&gt;x&lt;/b&gt; \\\\" in row
    # every row of the mapping table has the same number of unescaped pipes
    rows = [ln for ln in section(t, "Mappings").splitlines() if ln.startswith("|")]
    counts = {len(re.findall(r"(?<!\\)\|", r)) for r in rows}
    assert counts == {8}


def test_dax_with_backticks_and_source_formula(tmp_path):
    spec = build_spec()
    spec.measures[0] = spec.measures[0].model_copy(update={"dax": "\"a```b\" & \"|\"\n&`x`"})
    t = text(make_run(tmp_path, spec=spec))
    dax = section(t, "DAX translations")
    assert "````dax\n\"a```b\" & \"|\"\n&`x`\n````" in dax
    assert "NEEDS REVIEW" in dax
    assert "Sum(Amount) | `x`" in dax   # inline code span, pipe is safe there
    assert "Margin % \\]x'" in dax


def test_tricky_names(tmp_path):
    name = "Wéird 'N' [a]"
    run = make_run(tmp_path)
    ms = mappings()
    ms[0]["mstr_name"] = name
    w(run, "03_mapping.json", ms)
    t = text(run)
    assert "Wéird 'N' \\[a\\]" in t
    assert t.count("\n## ") == 8


def test_empty_dossier_includes_report_note(tmp_path):
    from mstr2pbi.compile.pbir import report_notes
    spec = make_spec([])
    run = make_run(tmp_path, spec=spec)
    w(run, "01_dossier.json", Dossier(id="D", name="E").model_dump_json())
    t = text(run)
    note = report_notes(spec)[0]
    assert note
    assert note in section(t, "Unmapped/flagged items")
    assert "Pages: 0" in t


def test_sort_stability(tmp_path):
    run = make_run(tmp_path)
    ms = mappings()
    a = text(run)
    w(run, "03_mapping.json", list(reversed(ms)))
    assert text(run) == a


def test_real_compile_run_dir(tmp_path):
    run = make_run(tmp_path)
    pbip = compile_pbip(build_spec(), run / "pbip")
    issues = validate_pbip(pbip)
    errors = sum(1 for i in issues if i.severity == "error")
    w(run, "validation.json", {"pbip": "/pbip/" + pbip.name, "errors": errors,
                               "warnings": len(issues) - errors,
                               "issues": [i.to_dict() for i in issues]})
    t = text(run)
    assert f"Validation: {errors} error(s), {len(issues) - errors} warning(s)" in t
    assert "WARNING" in section(t, "Unmapped/flagged items")
    assert "`pbip/Sales.pbip`" in t
    assert "Opens in Desktop: not yet verified" in t


NASTY = "p|<w>&\\x"


def test_redaction_everywhere_before_escaping(tmp_path):
    secrets_in = ["password=hunter2", "token: abc999", "https://user:pw@host/",
                  "-----BEGIN PRIVATE KEY-----\nMIIEQQQ\n-----END PRIVATE KEY-----"]
    blob = " ".join(secrets_in).replace("\n", " ")
    d = Dossier(id="D1", name=f"Title {blob} {NASTY}", pages=[Page(key="p1", name=f"Pg {blob}", visuals=[
        Visual(key="v1", name=f"Vis {NASTY}", mstr_type=f"t {blob}",
               metrics=[FieldRef(mstr_id="M1", name=f"Met {blob}", kind="metric",
                                 formula=f"f({blob}) {NASTY}")])])])
    spec = build_spec(flag=f"flag {blob} {NASTY}")
    spec.measures[0] = spec.measures[0].model_copy(
        update={"dax": f'"{blob} {NASTY}"', "name": f"M {NASTY}"})
    spec.pages[0].visuals[0].title = f"vt {blob} {NASTY}"
    run = make_run(tmp_path, notes=f"n {blob} {NASTY}", spec=spec)
    w(run, "01_dossier.json", d.model_dump_json())
    ms = mappings()
    ms[0].update(mstr_name=f"token: abc999 {NASTY}", evidence=["password=hunter2 " + NASTY],
                 flags=[f"fl {blob} {NASTY}"])
    w(run, "03_mapping.json", ms)
    w(run, "validation.json", {"issues": [{"severity": "warning", "path": "p",
                                           "message": f"m {blob} {NASTY}"}]})
    t = render_report(run, secrets=[NASTY]).read_text(encoding="utf-8")
    for bad in ["hunter2", "abc999", "user:pw", "MIIEQQQ", NASTY, "p|<w>", "p\\|&lt;w"]:
        assert bad not in t, bad
    assert "***" in t


def test_control_and_bidi_characters_stripped(tmp_path):
    bad = "a\x00b\x0cc\u202ed\u2066e\u200ff\x7fg\u2028h"
    spec = build_spec()
    spec.measures[0] = spec.measures[0].model_copy(update={"dax": "x" + bad})
    spec.pages[0].visuals[0].title = bad
    run = make_run(tmp_path, notes="line" + bad + "\nnext", spec=spec)
    ms = mappings()
    ms[0]["mstr_name"] = bad
    w(run, "03_mapping.json", ms)
    t = text(run)
    for ch in "\x00\x0c\u202e\u2066\u200f\x7f\u2028":
        assert ch not in t, repr(ch)
    assert "ab cdefg h" in t


def test_links_neutralised(tmp_path):
    ms = mappings()
    ms[0]["mstr_name"] = "![x](http://evil/a.png) [c](http://evil)"
    run = make_run(tmp_path, notes="[c](http://evil) ![i](http://evil/i.png)")
    w(run, "03_mapping.json", ms)
    t = text(run)
    assert "](" not in t.replace("\\](", "")
    assert "![" not in t.replace("!\\[", "")


def test_oversize_and_symlink_artifacts(tmp_path):
    run = make_run(tmp_path)
    w(run, "report_notes.md", "x" * (5 * 1024 * 1024 + 10))
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(mappings()), encoding="utf-8")
    (run / "03_mapping.json").unlink()
    (run / "03_mapping.json").symlink_to(outside)
    t = text(run)
    assert "`report_notes.md` is too large" in t
    assert "`03_mapping.json` could not be read (resolves outside" in t
    assert "Zed" not in t
