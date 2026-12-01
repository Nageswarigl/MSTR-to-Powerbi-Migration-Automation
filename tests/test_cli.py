"""CLI tests (Task 12): command wiring, exit codes, interactive loop, run-dir naming,
preflight --check-sources. Offline: sources and the chat model are fakes."""
from __future__ import annotations

import logging

import pytest
from cli_fakes import (
    DOSSIER_ID, SECRETS, SENTINEL, Harness, call, mysql_operational_error,
)
from langchain_core.messages import AIMessage
from typer.testing import CliRunner

from mstr2pbi import cli
from mstr2pbi.config import load_settings
from mstr2pbi.overrides import load_overrides
from mstr2pbi.sources.mstr import MstrError


@pytest.fixture
def h(monkeypatch, tmp_path):
    return Harness(monkeypatch, tmp_path)


# ---------------------------------------------------------------- help / wiring
def test_help_smoke():
    runner = CliRunner()
    res = runner.invoke(cli.app, ["--help"])
    assert res.exit_code == 0
    assert "migrate" in res.output and "preflight" in res.output
    res = runner.invoke(cli.app, ["migrate", "--help"])
    assert res.exit_code == 0
    for opt in ("--interactive", "--out", "--mode", "--config", "--overrides", "--notes",
                "--creds-dir"):
        assert opt in res.output, opt
    res = runner.invoke(cli.app, ["preflight", "--help"])
    assert res.exit_code == 0 and "--check-sources" in res.output


def test_entry_point_declared():
    import tomllib
    from pathlib import Path
    data = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    assert data["project"]["scripts"]["mstr2pbi"] == "mstr2pbi.cli:app"


def test_mode_rejects_unknown_value(h):
    res = h.run("migrate", DOSSIER_ID, "--mode", "live")
    assert res.exit_code == 2
    assert not h.source_touched()


# ---------------------------------------------------------------- resolution exit codes
def test_migrate_ambiguous_name_exits_2_with_candidates(h):
    h.ambiguous = True
    res = h.run("migrate", "Sales")
    assert res.exit_code == 2, res.output
    for cand in ("AAAA0000AAAA0000AAAA0000AAAA0001", "BBBB0000BBBB0000BBBB0000BBBB0002", "Sales"):
        assert cand in res.stderr
    assert "mstr.logout" in h.log
    assert "snowflake.init" not in h.log and "mysql.init" not in h.log
    assert h.run_dirs() == []


def test_migrate_not_found_exits_3(h):
    h.not_found = True
    res = h.run("migrate", "Nope")
    assert res.exit_code == 3, res.output
    assert "Nope" in res.stderr
    assert "mstr.logout" in h.log
    assert h.run_dirs() == []


def test_mstr_login_failure_exits_7_and_hides_details(h):
    h.mstr_login_error = ConnectionError("HTTPSConnectionPool(host='mstr.example')")
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 7, res.output
    assert "ConnectionError" in res.stderr
    assert "mstr.example" not in res.output


def test_preflight_failure_exits_before_touching_sources(h):
    h.ping_ok = False
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 6, res.output
    assert "preflight" in res.stderr.lower()
    assert "llm.init" in h.log
    assert not h.source_touched(), h.log
    assert not h.runs.exists()


def test_bad_config_exits_1(h, tmp_path):
    res = CliRunner().invoke(cli.app, ["migrate", DOSSIER_ID, "--config",
                                       str(tmp_path / "missing.yaml")])
    assert res.exit_code == 1
    assert not h.source_touched()


# ---------------------------------------------------------------- interactive loop
def interactive_script() -> list:
    return [call("ask_user", 1, question="Which MySQL column holds Revenue?"),
            call("confirm_mapping", 2, mstr_id="M1", mstr_name="Revenue", mysql_table="sales",
                 mysql_column="amount", note="by name"),
            AIMessage(content="done")]


def test_interactive_approve_saves_override(h):
    h.script = interactive_script()
    res = h.run("migrate", DOSSIER_ID, "--interactive", input="sales.amount\na\n")
    assert res.exit_code == 5, res.output  # no PBIP in this short script
    assert "Which MySQL column holds Revenue?" in res.stdout
    assert "sales" in res.stdout and "amount" in res.stdout
    ov = load_overrides(h.tmp / "overrides.yaml")
    assert ov["M1"].mysql_table == "sales" and ov["M1"].mysql_column == "amount"


def test_interactive_edit_saves_edited_override(h):
    h.script = interactive_script()
    res = h.run("migrate", DOSSIER_ID, "--interactive",
                input="no idea\nmaybe\ne\nsales\nregion\nuser said region\n")
    assert res.exit_code == 5, res.output
    ov = load_overrides(h.tmp / "overrides.yaml")
    assert ov["M1"].mysql_column == "region"


def test_interactive_reject_saves_nothing(h):
    h.script = interactive_script()
    res = h.run("migrate", DOSSIER_ID, "--interactive", input="x\nr\nwrong table\n")
    assert res.exit_code == 5, res.output
    assert not (h.tmp / "overrides.yaml").exists() or \
        "M1" not in load_overrides(h.tmp / "overrides.yaml")


def test_interactive_overrides_path_option(h):
    h.script = interactive_script()
    target = h.tmp / "ov" / "my_overrides.yaml"
    target.parent.mkdir()
    res = h.run("migrate", DOSSIER_ID, "--interactive", "--overrides", str(target),
                input="a\na\n")
    assert res.exit_code == 5, res.output
    assert load_overrides(target)["M1"].mysql_column == "amount"


def test_interactive_question_is_sanitised(h):
    h.script = [call("ask_user", 1, question=f"pw {SECRETS['mstr']} \x1b[2Jclear?"),
                AIMessage(content="done")]
    res = h.run("migrate", DOSSIER_ID, "--interactive", input="ok\n")
    assert SENTINEL not in res.output
    assert "\x1b" not in res.output


def test_handler_decisions_unit(monkeypatch):
    answers = iter(["e", "t2", "c2", "n2"])
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: next(answers))
    handler = cli.make_interrupt_handler([])
    req = {"action_requests": [{"name": "confirm_mapping", "args": {
        "mstr_id": "M1", "mstr_name": "Rev", "mysql_table": "t", "mysql_column": "c"}}],
        "review_configs": [{"action_name": "confirm_mapping",
                            "allowed_decisions": ["approve", "edit", "reject"]}]}
    [d] = handler(req)
    assert d["type"] == "edit"
    assert d["edited_action"] == {"name": "confirm_mapping", "args": {
        "mstr_id": "M1", "mstr_name": "Rev", "mysql_table": "t2", "mysql_column": "c2",
        "note": "n2"}}


# ---------------------------------------------------------------- run dir naming
@pytest.mark.parametrize("name", ["../x", "../../evil", "a/b", "a\\b", "a\x00b", "..", ".",
                                  "", "/etc/passwd", "CON", "nul.txt", " .. ", "x" * 300])
def test_safe_dirname_cannot_escape(name, tmp_path):
    s = cli.safe_dirname(name, fallback=DOSSIER_ID)
    assert s and s not in (".", "..")
    assert "/" not in s and "\\" not in s and "\x00" not in s
    assert not s.startswith(".")
    assert len(s) <= 80
    base = (tmp_path / "runs").resolve()
    assert (base / s).resolve().parent == base
    assert s.split(".")[0].upper() not in ("CON", "NUL")


def test_safe_dirname_keeps_readable_names():
    assert cli.safe_dirname("Sales Dossier", fallback="X") == "Sales Dossier"
    assert cli.safe_dirname("Région 2024", fallback="X") == "Région 2024"
    assert cli.safe_dirname("", fallback=DOSSIER_ID) == DOSSIER_ID


def test_run_dir_traversal_name_stays_in_runs(h):
    h.dossier_name = "../../evil"
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 5, res.output
    [d] = h.run_dirs()
    assert d.parent == h.runs
    assert not (h.tmp / "evil").exists() and not (h.tmp.parent / "evil").exists()


def test_existing_run_dir_is_archived_not_reused(h):
    old = h.runs / "Sales Dossier"
    (old / "pbip").mkdir(parents=True)
    (old / "pbip" / "stale.pbip").write_text("{}")
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 5, res.output  # the stale PBIP must not count
    names = [p.name for p in h.run_dirs()]
    assert "Sales Dossier" in names
    assert any(n.startswith("Sales Dossier.prev-") for n in names)
    assert not (old / "pbip" / "stale.pbip").exists()


def test_out_must_be_new_or_empty(h):
    out = h.tmp / "custom"
    out.mkdir()
    (out / "keep.txt").write_text("user data")
    res = h.run("migrate", DOSSIER_ID, "--out", str(out))
    assert res.exit_code == 1, res.output
    assert (out / "keep.txt").read_text() == "user data"
    assert "mstr.logout" in h.log


def test_out_option_used(h):
    out = h.tmp / "elsewhere" / "run1"
    res = h.run("migrate", DOSSIER_ID, "--out", str(out))
    assert res.exit_code == 5, res.output
    assert (out / "REPORT.md").is_file()


# ---------------------------------------------------------------- preflight command
def test_preflight_ok_without_sources(h):
    res = h.run("preflight")
    assert res.exit_code == 0, res.output
    assert "OK" in res.stdout
    assert not h.source_touched()


def test_preflight_llm_failure_exits_1(h):
    h.ping_ok = False
    res = h.run("preflight")
    assert res.exit_code == 1
    assert "LLM: FAIL" in res.output
    assert "tool" in res.output


def test_preflight_check_sources_pass(h):
    res = h.run("preflight", "--check-sources")
    assert res.exit_code == 0, res.output
    for system in ("LLM", "MSTR", "Snowflake", "MySQL"):
        assert f"{system}: PASS" in res.stdout
    assert {"mstr.logout", "snowflake.close", "mysql.close"} <= set(h.log)


def test_preflight_check_sources_fail_messages_are_safe(h):
    h.mstr_login_error = MstrError(f"login failed on mstr.example password={SECRETS['mstr']}")
    h.mysql_error = mysql_operational_error()
    res = h.run("preflight", "--check-sources")
    assert res.exit_code == 1
    out = res.output
    assert "MSTR: FAIL (MstrError)" in out
    assert "Snowflake: PASS" in out
    assert "MySQL: FAIL (SourceError: OperationalError)" in out
    assert "VPN" in out and "allow-list" in out
    for bad in ("mstr.example", "mysql.example", "platform.example", SENTINEL, "my-user",
                "mstr-user"):
        assert bad not in out, bad
    assert {"mstr.logout", "snowflake.close", "mysql.close"} <= set(h.log)


# ---------------------------------------------------------------- settings / logging
def test_mysql_connect_timeout_setting(h, monkeypatch):
    s = load_settings(h.cfg, creds_dir=h.creds)
    assert s.mysql.connect_timeout == 10
    seen = {}

    class FakeConn:
        def close(self):
            pass

    import pymysql
    monkeypatch.setattr(pymysql, "connect", lambda **kw: seen.update(kw) or FakeConn())
    from mstr2pbi.sources.mysql import MysqlMetadata
    s.mysql.connect_timeout = 4
    MysqlMetadata(s)._connection()
    assert seen["connect_timeout"] == 4


def test_redacting_filter_scrubs_messages_args_and_tracebacks():
    flt = cli.RedactingFilter(["hunter2-secret"])
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "pw=%s token %s",
                            ("hunter2-secret", "Bearer abc.def-123"), None)
    assert flt.filter(rec)
    assert "hunter2-secret" not in rec.getMessage()
    assert "abc.def-123" not in rec.getMessage()
    try:
        raise ValueError("boom hunter2-secret")
    except ValueError:
        import sys
        rec2 = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    flt.filter(rec2)
    assert "hunter2-secret" not in logging.Formatter().format(rec2)
