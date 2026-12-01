"""Offline end-to-end runs of ``mstr2pbi migrate`` (Task 12).

The REAL compiled Deep Agents graph runs with a scripted fake chat model; the tools are
backed by fake MSTR / Snowflake / MySQL sources. No network.
"""
from __future__ import annotations

import json
import logging

import pytest
from cli_fakes import DOSSIER_ID, SECRETS, SENTINEL, Harness, e2e_script

from mstr2pbi import cli
from mstr2pbi.validate import Issue, validate_pbip

HEADINGS = ["## Summary", "## Data gathered", "## Mappings", "## DAX translations",
            "## Assumptions", "## Unmapped/flagged items", "## Implementation details",
            "## Manual-verification checklist"]


@pytest.fixture
def h(monkeypatch, tmp_path):
    return Harness(monkeypatch, tmp_path)


def test_e2e_offline_fake_llm_produces_pbip_and_report(h):
    h.script = e2e_script()
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 0, res.output
    run_dir = h.runs / "Sales Dossier"
    assert h.run_dirs() == [run_dir]
    pbips = list((run_dir / "pbip").glob("*.pbip"))
    assert len(pbips) == 1
    assert [i for i in validate_pbip(pbips[0]) if i.severity == "error"] == []
    report = (run_dir / "REPORT.md").read_text(encoding="utf-8")
    for heading in HEADINGS:
        assert heading in report, heading
    for name in ("01_dossier.json", "02_schemas.json", "03_mapping.json", "04_spec.json",
                 "validation.json", "validation.txt", "report_notes.md"):
        assert (run_dir / name).is_file(), name
    # summary on stdout: run folder, pbip path, counts
    assert str(run_dir.resolve()) in res.stdout
    assert str(pbips[0].resolve()) in res.stdout
    assert "0 error(s)" in res.stdout
    assert "Flagged items:" in res.stdout
    # sources were cleaned up
    assert "mstr.logout" in h.log and "snowflake.close" in h.log and "mysql.close" in h.log


def test_e2e_validation_outputs_written_when_missing(h, monkeypatch):
    h.script = e2e_script()
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 0, res.output
    run_dir = h.run_dirs()[0]
    (run_dir / "validation.json").unlink()
    (run_dir / "validation.txt").unlink()
    # re-run the deterministic post-steps only
    code = cli.finish_run(run_dir, mode="import", agent_error=None, secrets=[])
    assert code == 0
    data = json.loads((run_dir / "validation.json").read_text())
    assert data["errors"] == 0 and isinstance(data["issues"], list)
    assert (run_dir / "validation.txt").read_text().strip().endswith("No issues found.")


def test_exit_4_when_pbip_has_validation_errors(h, monkeypatch):
    h.script = e2e_script()
    monkeypatch.setattr(cli, "validate_pbip",
                        lambda path: [Issue("error", "definition/x.json", "broken binding")])
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 4, res.output
    assert "1 error(s)" in res.stdout
    assert (h.run_dirs()[0] / "REPORT.md").is_file()


def test_exit_5_when_agent_produces_no_pbip(h):
    h.script = []  # the model just says "done"
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 5, res.output
    run_dir = h.run_dirs()[0]
    report = (run_dir / "REPORT.md").read_text(encoding="utf-8")
    assert "No PBIP was produced" in report
    assert "not produced" in res.stdout.lower()


def test_agent_crash_still_logs_out_closes_and_renders_report(h):
    h.script = [RuntimeError("model endpoint exploded")]
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 5, res.output
    assert {"mstr.logout", "snowflake.close", "mysql.close"} <= set(h.log)
    run_dir = h.run_dirs()[0]
    assert "RuntimeError" in (run_dir / "REPORT.md").read_text(encoding="utf-8")


def test_directquery_mode_is_flagged_in_report(h):
    h.script = e2e_script()
    res = h.run("migrate", DOSSIER_ID, "--mode", "directquery")
    assert res.exit_code == 0, res.output
    run_dir = h.run_dirs()[0]
    report = (run_dir / "REPORT.md").read_text(encoding="utf-8")
    assert "DirectQuery" in report and "untested" in report
    assert "written by the mstr2pbi CLI" in report
    spec = json.loads((run_dir / "04_spec.json").read_text())
    assert any("directquery" in f.lower() for f in spec["flags"])


def test_no_secret_in_run_folder_or_logs(h, caplog):
    caplog.set_level(logging.DEBUG)
    # the agent's final message leaks a secret: the CLI logs it, the filter must redact it
    h.script = e2e_script(final=f"Done. (debug: mysql password {SECRETS['mysql']})")
    res = h.run("migrate", DOSSIER_ID, "--verbose", "--notes", "Revenue is net of tax")
    assert res.exit_code == 0, res.output
    files = [p for p in h.runs.rglob("*") if p.is_file()]
    assert len(files) > 10
    for p in files:
        assert SENTINEL.encode() not in p.read_bytes(), p
    assert SENTINEL not in res.stdout
    assert SENTINEL not in res.stderr
    assert caplog.records, "expected log records"
    assert "Agent finished" in caplog.text
    assert "login with" in caplog.text and "abc.def" not in caplog.text
    for rec in caplog.records:
        assert SENTINEL not in rec.getMessage(), rec.name
    assert SENTINEL not in caplog.text
    assert "abc.def" not in res.stderr
