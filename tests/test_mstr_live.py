"""Live, read-only checks against the dev MSTR server. Opt-in: ``pytest -m live``.

Reads ``mstr_creds.json`` from ``$MSTR2PBI_CREDS_DIR`` (default: the repo's parent
folder). Nothing is written to disk; credentials are never printed.
"""
import json
import os
from pathlib import Path

import pytest

from mstr2pbi.config import MstrSettings
from mstr2pbi.sources.mstr import MstrClient, normalize_dossier

pytestmark = pytest.mark.live

PROJECT = os.environ.get("MSTR2PBI_PROJECT_ID", "2B56FACA0046FBDB54EBEDA9229C93DD")
SAMPLES = ["B94CD5C0834E941FC3C4A9A9E1344716", "C972814A71470DB22993DBB3DDDC514F"]
CREDS = Path(os.environ.get("MSTR2PBI_CREDS_DIR", Path(__file__).resolve().parents[2])) / "mstr_creds.json"


@pytest.fixture(scope="module")
def client():
    if not CREDS.is_file():
        pytest.skip("mstr_creds.json not available")
    c = MstrClient(MstrSettings(**json.loads(CREDS.read_text()), project_id=PROJECT))
    c.login()
    yield c
    c.logout()


@pytest.mark.parametrize("dossier_id", SAMPLES)
def test_live_definition_normalizes_with_bindings(client, dossier_id):
    bundle = client.get_dossier_definition(dossier_id)
    assert bundle["errors"] == []
    d = normalize_dossier(bundle)
    assert d.pages
    visuals = [v for p in d.pages for v in p.visuals if not v.mstr_type.startswith("field:")]
    assert visuals and all(v.position is not None for v in visuals)
    assert any(v.rows or v.columns or v.metrics for v in visuals)
    # the name resolves back to the same ID
    assert client.find_dossier(d.name) == dossier_id


@pytest.mark.parametrize("dossier_id", SAMPLES)
def test_live_lineage_has_sql_and_column_mapping(client, dossier_id):
    lin = client.get_lineage(dossier_id)
    assert lin["datasets"]
    for ds in lin["datasets"]:
        assert ds["sql"] and "error" not in ds
        assert ds["attributes"] or ds["metrics"]
