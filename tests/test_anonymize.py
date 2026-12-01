import json
from pathlib import Path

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


def test_committed_fixtures_contain_no_secrets_or_hosts():
    """Guard: fixtures must not contain URLs or credential-looking strings."""
    for p in list((FIX / "mstr").glob("*.json")) + list((FIX / "synthetic").glob("*.json")):
        text = p.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, p
        assert "X-MSTR-AuthToken" not in text and "password" not in text.lower(), p
