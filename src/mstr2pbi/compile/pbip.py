"""Assemble a Power BI Project (PBIP) folder from a ReportSpec.

Layout (``<stem>`` = ``ReportSpec.name`` made filesystem-safe by ``tmdl.safe_file_stem``)::

    <out_dir>/<stem>.pbip                 pbipProperties 1.0.0: artifacts[0].report.path
    <out_dir>/<stem>.SemanticModel/       compile_semantic_model (TMDL) + .platform
    <out_dir>/<stem>.Report/              compile_report (PBIR), definition.pbir byPath
                                          "../<stem>.SemanticModel" + .platform

``.platform`` files (gitIntegration platformProperties 2.0.0) are what Desktop writes when it
saves a PBIP; Desktop does not require them, but they carry the real display name
(``metadata.displayName`` = ``ReportSpec.name``). Their ``logicalId`` is a uuid5 of the item
type and the stem, so output is deterministic.
"""
from __future__ import annotations

import uuid
from pathlib import Path

from mstr2pbi.compile.pbir import compile_report, dump_json
from mstr2pbi.compile.tmdl import compile_semantic_model, safe_file_stem
from mstr2pbi.models import ReportSpec

PBIP_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/pbip/pbipProperties/1.0.0/schema.json"
PLATFORM_SCHEMA = ("https://developer.microsoft.com/json-schemas/fabric/gitIntegration/"
                   "platformProperties/2.0.0/schema.json")
_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "mstr2pbi:item")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _platform(item_type: str, display_name: str, stem: str) -> dict:
    return {
        "$schema": PLATFORM_SCHEMA,
        "metadata": {"type": item_type, "displayName": display_name},
        "config": {"version": "2.0",
                   "logicalId": str(uuid.uuid5(_ID_NAMESPACE, f"{item_type}\x00{stem}"))},
    }


def compile_pbip(spec: ReportSpec, out_dir: Path) -> Path:
    """Write ``<stem>.pbip``, ``<stem>.SemanticModel/`` and ``<stem>.Report/``; return the .pbip."""
    out_dir = Path(out_dir)
    stem = safe_file_stem(spec.name, set())
    model_dir = out_dir / f"{stem}.SemanticModel"
    report_dir = out_dir / f"{stem}.Report"
    compile_semantic_model(spec, model_dir)
    _write_text(model_dir / ".platform", dump_json(_platform("SemanticModel", spec.name, stem)))
    compile_report(spec, report_dir, model_dir.name)
    _write_text(report_dir / ".platform", dump_json(_platform("Report", spec.name, stem)))
    pbip = out_dir / f"{stem}.pbip"
    _write_text(pbip, dump_json({
        "$schema": PBIP_SCHEMA,
        "version": "1.0",
        "artifacts": [{"report": {"path": report_dir.name}}],
        "settings": {"enableAutoRecovery": True},
    }))
    return pbip
