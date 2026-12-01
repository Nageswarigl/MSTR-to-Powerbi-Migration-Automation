import json
import re
from pathlib import Path

import pytest

from mstr2pbi.anonymize import anonymize

FIX = Path(__file__).parent / "fixtures"

ATTR_ID = "4C9B87034DB5481E9237824FDD27208F"
RAW = {
    "id": "B94CD5C0834E941FC3C4A9A9E1344716",
    "name": "Acme Quarterly Board Pack",
    "chapters": [{
        "key": "K36",
        "name": "Chapter Revenue",
        "pages": [{
            "key": "W8365386E22DF4178B97D93D46C459AA4",
            "name": "Page Secret",
            "visualizations": [{"key": "IGK1F07DE80994B762F938BC1A8B5DAB643",
                                "name": "Revenue by Customer", "visualizationType": "bar_chart"}],
        }],
        "filters": [{
            "key": "WA79F9371783145FAAF0E075DAB800BFB",
            "name": "Customer status",
            "summary": "Customer status In List Platinum",
            "source": {"id": ATTR_ID, "name": "Customer status", "type": 12},
            "selectorType": "attribute_element_list",
            "displayStyle": "check_boxes",
            "currentSelection": {"selectionStatus": "included", "allSelected": False,
                                 "elements": [{"id": f"hPlatinum;{ATTR_ID}", "name": "Platinum"}]},
        }],
    }],
    "datasets": {"77D049C7684FA29692ACAFA7F94B7611": {
        "name": "acme_orders", "st": 768,
        "mx": [{"n": "Gross Revenue", "did": "AAAABBBBCCCCDDDDEEEEFFFF00001111"},
               {"n": "Net Revenue", "did": "AAAABBBBCCCCDDDDEEEEFFFF00002222", "um": True,
                "f": "[Gross Revenue] - Sum([Discount]){~+} * 'Platinum'"}],
    }},
    "templateMetrics": {"id": "00000000000000000000000000000000"},
    "fmts": {"top": "100px", "left": "0", "width": "12.5pt", "height": ""},
    "formValues": ["S-10989", "Hide Analytics Configuration"],
    "dataType": "varChar",
    "baseFormCategory": "DESC",
    "min": 3.5,
    "flag": True,
    "nothing": None,
}
ORIGINAL_STRINGS = [
    "Acme Quarterly Board Pack", "Chapter Revenue", "Page Secret", "Revenue by Customer",
    "Customer status", "Platinum", "acme_orders", "Gross Revenue", "Net Revenue", "Discount",
    "S-10989", "Hide Analytics Configuration",
    "B94CD5C0834E941FC3C4A9A9E1344716", ATTR_ID, "W8365386E22DF4178B97D93D46C459AA4",
    "77D049C7684FA29692ACAFA7F94B7611", "AAAABBBBCCCCDDDDEEEEFFFF00001111",
]


def _shape(o):
    """Structure signature: dict keys (except ID-like keys) + value types + list lengths."""
    if isinstance(o, dict):
        return {("<id>" if len(k) >= 32 else k): _shape(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_shape(v) for v in o]
    return type(o).__name__


def test_anonymize_keeps_structure_removes_names():
    out = anonymize(RAW, seed="s1")
    text = json.dumps(out)
    for s in ORIGINAL_STRINGS:
        assert s not in text, s
    assert _shape(out) == _shape(RAW)
    # structural enums, layout units, numbers, booleans, sentinel id are kept
    assert out["chapters"][0]["pages"][0]["visualizations"][0]["visualizationType"] == "bar_chart"
    assert out["chapters"][0]["key"] == "K36"
    flt = out["chapters"][0]["filters"][0]
    assert flt["selectorType"] == "attribute_element_list"
    assert flt["currentSelection"]["selectionStatus"] == "included"
    assert out["fmts"] == RAW["fmts"]
    assert out["dataType"] == "varChar" and out["baseFormCategory"] == "DESC"
    assert out["min"] == 3.5 and out["flag"] is True and out["nothing"] is None
    assert out["templateMetrics"]["id"] == "0" * 32
    # input not mutated
    assert RAW["name"] == "Acme Quarterly Board Pack"


def test_anonymize_is_consistent_and_seeded():
    out = anonymize(RAW, seed="s1")
    assert out == anonymize(RAW, seed="s1")
    assert out != anonymize(RAW, seed="s2")
    flt = out["chapters"][0]["filters"][0]
    # same original string -> same pseudonym everywhere
    assert flt["name"] == flt["source"]["name"]
    # IDs hashed consistently, keep 32-hex form and prefixes
    new_attr = flt["source"]["id"]
    assert len(new_attr) == 32 and new_attr != ATTR_ID and new_attr.isalnum()
    el = flt["currentSelection"]["elements"][0]
    assert el["id"].startswith("h") and el["id"].endswith(";" + new_attr)
    assert el["id"][1:-33] == el["name"]
    vkey = out["chapters"][0]["pages"][0]["visualizations"][0]["key"]
    assert vkey.startswith("IGK") and len(vkey) == 35
    # dict keys that are IDs are hashed the same way as values
    (ds_key,) = out["datasets"]
    assert ds_key == anonymize({"id": "77D049C7684FA29692ACAFA7F94B7611"}, seed="s1")["id"]
    # formula keeps syntax, bracketed names map to the same pseudonyms as the metric names
    mx = out["datasets"][ds_key]["mx"]
    f = mx[1]["f"]
    assert f.startswith(f"[{mx[0]['n']}] - Sum([") and f.endswith("]){~+} * " + repr(el["name"]))


def test_anonymize_formula_level_names_and_inline_ids():
    f = ("Avg<UseLookupForAttributes=False >([Cycle days]){Region+, [Sales Rep]+}"
         "<E257EE2701604E4DA6B9CA909DCB98E9> + Case((Margin > 0.5), 1, 0)")
    out = anonymize({"f": f}, seed="s1")["f"]
    for s in ("Cycle days", "Region", "Sales Rep", "Margin", "E257EE2701604E4DA6B9CA909DCB98E9"):
        assert s not in out, s
    assert out.startswith("Avg<UseLookupForAttributes=False >([s_")
    assert "Case((s_" in out and "> 0.5), 1, 0)" in out
    hashed = anonymize({"id": "E257EE2701604E4DA6B9CA909DCB98E9"}, seed="s1")["id"]
    assert f"<{hashed}>" in out


PSEUDO = r"s_[0-9a-f]{10}"


@pytest.mark.parametrize(
    "formula,names",
    [
        ("Case((Margin < 0.5),1,0)", ["Margin"]),
        ("Case((Margin<0.5),1,0)", ["Margin"]),
        ("Region = 'East'", ["Region", "East"]),
        ("Revenue <> 0", ["Revenue"]),
        ("Revenue>=10 And Cost<=5", ["Revenue", "Cost"]),
        ("Sum(Österreich) + Count(Ümsatz_ÅR)", ["Österreich", "Ümsatz_ÅR", "sterreich", "msatz"]),
        ("a.Customer_name", ["Customer_name"]),
        ("Customer@DESC = 'Bob' And [Sales Rep]@[Full name] <> 'x'",
         ["Customer", "DESC", "Bob", "Sales Rep", "Full name"]),
        ("Max(Revenue){Region+, ~Country}", ["Revenue", "Region", "Country"]),
        ("Rank<BreakBy={Region}, ASC=False>(Revenue)", ["Region", "Revenue"]),
    ],
)
def test_anonymize_formula_removes_bare_names(formula, names):
    out = anonymize({"f": formula}, seed="s1")["f"]
    for n in names:
        assert n not in out, (n, out)


@pytest.mark.parametrize(
    "formula,kept_prefix",
    [
        ("Sum<UseLookupForAttributes=False >([X]){~+}", "Sum<UseLookupForAttributes=False >(["),
        ("Count<Null=True , UseLookupForAttributes=False >(\"x\"){~}",
         "Count<Null=True , UseLookupForAttributes=False >(\""),
        ("Rank<BreakBy={Region}, ASC=False>(Revenue)", "Rank<BreakBy={s_"),
    ],
)
def test_anonymize_formula_keeps_parameter_blocks(formula, kept_prefix):
    out = anonymize({"f": formula}, seed="s1")["f"]
    assert out.startswith(kept_prefix), out
    assert re.search(r"ASC=False>\(" + PSEUDO + r"\)$", out) or "ASC" not in formula


@pytest.mark.parametrize(
    "formula,names",
    [
        ("Revenue < 5 And Region = 'E' And Cost > 3", ["Revenue", "Region", "Cost"]),
        ("A < 5 And B = 'x' And C > 3", ["A ", "B ", "C "]),
        ("Revenue<Region=1>Cost", ["Revenue", "Region", "Cost"]),
        ("Sum<UseLookupForAttributes=False >(Revenue) + "
         "Case((Margin < 1 And Region = 'E' And Cost > 3),1,0)",
         ["Revenue", "Margin", "Region", "Cost"]),
    ],
)
def test_anonymize_comparison_is_not_a_parameter_block(formula, names):
    out = anonymize({"f": formula}, seed="s1")["f"]
    for n in names:
        assert n not in out, (n, out)


def test_anonymize_mixed_param_block_and_comparison_shape():
    out = anonymize({"f": "Sum<UseLookupForAttributes=False >(Revenue) + "
                          "Case((Margin < 1 And Region = 'E' And Cost > 3),1,0)"}, seed="s1")["f"]
    assert re.fullmatch(
        rf"Sum<UseLookupForAttributes=False >\({PSEUDO}\) \+ "
        rf"Case\(\({PSEUDO} < 1 And {PSEUDO} = '{PSEUDO}' And {PSEUDO} > 3\),1,0\)", out), out


@pytest.mark.parametrize(
    "formula,expected",
    [
        ("Sum<UseLookupForAttributes=False >(Revenue)",
         rf"Sum<UseLookupForAttributes=False >\({PSEUDO}\)"),
        ("Count<Null=True , UseLookupForAttributes=False >([X])",
         rf"Count<Null=True , UseLookupForAttributes=False >\(\[{PSEUDO}\]\)"),
        ("Rank<BreakBy={Region}, ASC=False>(Revenue)",
         rf"Rank<BreakBy=\{{{PSEUDO}\}}, ASC=False>\({PSEUDO}\)"),
        ("Rank <BreakBy={Region, Year}>(Revenue)",
         rf"Rank <BreakBy=\{{{PSEUDO}, {PSEUDO}\}}>\({PSEUDO}\)"),
    ],
)
def test_anonymize_parameter_block_preserved_exactly(formula, expected):
    out = anonymize({"f": formula}, seed="s1")["f"]
    assert re.fullmatch(expected, out), out


def test_anonymize_formula_operators_and_numbers_kept():
    out = anonymize({"f": "Case((Margin < 0.5),1,0) + (Revenue <> 0) + 1e5"}, seed="s1")["f"]
    assert re.fullmatch(rf"Case\(\({PSEUDO} < 0\.5\),1,0\) \+ \({PSEUDO} <> 0\) \+ 1e5", out), out


# ---- structural scan of committed, anonymised fixtures ----
from mstr2pbi.anonymize import KEEP_KEYS  # noqa: E402

FORMULA_KEYS = {"f", "formula", "text"}
# MSTR function / parameter / keyword names allowed verbatim in anonymised formulas.
MSTR_FORMULA_WORDS = {
    "sum", "avg", "count", "median", "max", "min", "case", "if", "rank", "abs", "stdev",
    "uselookupforattributes", "null", "true", "false", "and", "or", "not", "distinct",
    "breakby", "sortby", "asc", "fact", "attribute", "in", "between", "like", "is",
}
_HASHED = re.compile(r"[A-Z]{0,3}[0-9A-F]{32}")
_ELEM = re.compile(rf"h{PSEUDO};[0-9A-F]{{32}}")
_SAFE_TOKEN = re.compile(rf"\[{PSEUDO}\]|'{PSEUDO}'|\"{PSEUDO}\"|{PSEUDO}|[0-9A-F]{{32}}")
_WORD = re.compile(r"(?<!\w)[^\W\d]\w*")  # (?<!\w): not the "e5" inside 1e5


def _scan(o, key=None, path="$"):
    """Yield (path, value) for every string that is not provably anonymised."""
    if isinstance(o, dict):
        for k, v in o.items():
            yield from _scan(v, k, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _scan(v, key, f"{path}[{i}]")
    elif isinstance(o, str):
        if (o == "" or re.fullmatch(PSEUDO, o) or _HASHED.fullmatch(o) or _ELEM.fullmatch(o)
                or re.fullmatch(r"K\d+", o) or key in KEEP_KEYS):
            return
        if key in FORMULA_KEYS:
            rest = _SAFE_TOKEN.sub(" ", o)
            # a word directly followed by "(" is a function call; others must be known
            bad = [m.group() for m in _WORD.finditer(rest)
                   if m.group().lower() not in MSTR_FORMULA_WORDS
                   and not re.match(r"\s*\(", rest[m.end():])]
            if not bad:
                return
        yield path, o


@pytest.mark.parametrize("path", sorted((FIX / "mstr").glob("*.json")), ids=lambda p: p.name)
def test_anonymised_fixtures_have_only_pseudonyms(path):
    leaks = list(_scan(json.loads(path.read_text(encoding="utf-8"))))
    assert leaks == [], leaks[:10]


def test_scan_detects_leaks():
    assert list(_scan({"name": "Revenue"}))
    assert list(_scan({"f": "Sum([s_0123456789]) + Margin"}))
    assert not list(_scan({"f": "Sum<UseLookupForAttributes=False >([s_0123456789]){~+}"}))
    assert not list(_scan(anonymize({"f": "Case((Margin < 0.5),1,0)", "n": "Österreich"}, "s")))


def test_committed_fixtures_contain_no_secrets_or_hosts():
    """Guard: fixtures must not contain URLs or credential-looking strings."""
    for p in list((FIX / "mstr").glob("*.json")) + list((FIX / "synthetic").glob("*.json")):
        text = p.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, p
        assert "X-MSTR-AuthToken" not in text and "password" not in text.lower(), p
