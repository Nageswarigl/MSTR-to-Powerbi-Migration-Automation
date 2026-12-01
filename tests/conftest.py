"""Shared test helpers: validate emitted PBIP JSON against the vendored Microsoft schemas."""
import json
from pathlib import Path

import pytest
from jsonschema import Draft7Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT7

SCHEMA_ROOT = Path(__file__).resolve().parents[1] / "src" / "mstr2pbi" / "schemas"
SCHEMA_BASE = "https://developer.microsoft.com/json-schemas/"


def _registry() -> Registry:
    resources = []
    for p in sorted(SCHEMA_ROOT.rglob("*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        res = Resource.from_contents(doc, default_specification=DRAFT7)
        # register under the path-derived URL (what relative $refs resolve to) and the $id
        resources.append((SCHEMA_BASE + p.relative_to(SCHEMA_ROOT).as_posix(), res))
        if "$id" in doc:
            resources.append((doc["$id"], res))
    return Registry().with_resources(resources)


_REGISTRY = _registry()


def validate_pbip_json(path: Path) -> None:
    """Validate one emitted JSON file against the vendored schema named by its ``$schema``."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    url = doc["$schema"]
    assert url.startswith(SCHEMA_BASE), url
    schema_file = SCHEMA_ROOT / url[len(SCHEMA_BASE):]
    assert schema_file.is_file(), f"{path}: schema not vendored: {url}"
    schema = json.loads(schema_file.read_text(encoding="utf-8"))
    errors = sorted(Draft7Validator(schema, registry=_REGISTRY).iter_errors(doc), key=str)
    assert not errors, f"{path}: " + "; ".join(e.message for e in errors[:5])


@pytest.fixture
def schema_validate():
    return validate_pbip_json
