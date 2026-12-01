"""Regression tests for the final whole-branch review fixes (I1-I9, a-h)."""
from __future__ import annotations

import pytest
from test_agent import draft_spec, make_ctx, tools_by_name, write

from mstr2pbi.agent.tools import load_spec_draft, mysql_server


# ---------------------------------------------------------------- I1 MySQL port
@pytest.mark.parametrize("host,port,expected", [
    ("mysql.example", 3306, "mysql.example"),
    ("mysql.example", 3307, "mysql.example:3307"),
    ("10.0.0.5", 13306, "10.0.0.5:13306"),
    ("::1", 3307, "[::1]:3307"),
    ("[fe80::1]", 3307, "[fe80::1]:3307"),
    ("[fe80::1]", 3306, "[fe80::1]"),
    ("::1", 3306, "::1"),
    ("mysql.example:3310", 3307, "mysql.example:3310"),  # explicit port in host wins
])
def test_mysql_server_formats_port(host, port, expected):
    assert mysql_server(host, port) == expected


def test_default_port_keeps_bare_host_in_spec(tmp_path):
    ctx = make_ctx(tmp_path)
    write(ctx.run_dir / "04_spec.draft.json", draft_spec())
    assert load_spec_draft(ctx, "/04_spec.draft.json").mysql_host == "mysql.example"


def test_custom_port_reaches_emitted_m_source(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.settings.mysql.port = 3307
    write(ctx.run_dir / "04_spec.draft.json", draft_spec())
    out = tools_by_name(ctx)["compile_pbip_from_spec"].invoke({"spec_path": "/04_spec.draft.json"})
    assert "0 error(s)" in out, out
    tmdl = "\n".join(p.read_text(encoding="utf-8")
                     for p in (ctx.run_dir / "pbip").rglob("*.tmdl"))
    assert 'MySQL.Database("mysql.example:3307", "datamart"' in tmdl


# ---------------------------------------------------------------- I5 fsguard run root
ROOT_SPELLINGS = ["/", "/.", ".", "", "//", "/./", "./"]


def _snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _populate(run_dir):
    (run_dir / "01_dossier.json").write_text("ORIG", encoding="utf-8")
    (run_dir / "notes").mkdir()
    (run_dir / "notes" / "a.md").write_text("draft", encoding="utf-8")
    (run_dir / "pbip").mkdir()
    (run_dir / "pbip" / "x.tmdl").write_text("ORIG", encoding="utf-8")


@pytest.mark.parametrize("path", ROOT_SPELLINGS)
@pytest.mark.parametrize("kind", ["composite", "guarded"])
def test_backend_refuses_deleting_or_writing_the_run_root(tmp_path, path, kind):
    from mstr2pbi.agent.build import build_backend
    from mstr2pbi.agent.fsguard import GuardedFilesystemBackend
    ctx = make_ctx(tmp_path)
    _populate(ctx.run_dir)
    before = _snapshot(ctx.run_dir)
    backend = (build_backend(ctx.run_dir) if kind == "composite"
               else GuardedFilesystemBackend(root_dir=ctx.run_dir))
    res = backend.delete(path)
    assert res.error, path
    assert ctx.run_dir.is_dir()
    assert backend.write(path, "HACK").error
    assert _snapshot(ctx.run_dir) == before


def test_backend_refuses_deleting_a_symlink_alias_of_the_root(tmp_path):
    from mstr2pbi.agent.build import build_backend
    ctx = make_ctx(tmp_path)
    _populate(ctx.run_dir)
    (ctx.run_dir / "alias").symlink_to(ctx.run_dir, target_is_directory=True)
    before = _snapshot(ctx.run_dir / "notes")
    assert build_backend(ctx.run_dir).delete("/alias/").error
    assert (ctx.run_dir / "01_dossier.json").is_file()
    assert _snapshot(ctx.run_dir / "notes") == before


def test_backend_still_deletes_agent_drafts(tmp_path):
    from mstr2pbi.agent.build import build_backend
    ctx = make_ctx(tmp_path)
    _populate(ctx.run_dir)
    backend = build_backend(ctx.run_dir)
    assert not backend.delete("/notes/a.md").error
    assert not backend.delete("/notes").error
    assert not (ctx.run_dir / "notes").exists()
    assert (ctx.run_dir / "01_dossier.json").is_file()


# ---------------------------------------------------------------- I7 exception-safe commit
def _canonical(run_dir):
    return {p.relative_to(run_dir).as_posix(): p.read_bytes() for p in run_dir.rglob("*")
            if p.is_file() and p.relative_to(run_dir).parts[0] in (
                "pbip", "04_spec.json", "validation.json", "validation.txt")}


def _compiled_ctx(tmp_path):
    ctx = make_ctx(tmp_path)
    write(ctx.run_dir / "04_spec.draft.json", draft_spec())
    tool = tools_by_name(ctx)["compile_pbip_from_spec"]
    assert "0 error(s)" in tool.invoke({"spec_path": "/04_spec.draft.json"})
    changed = draft_spec()
    changed["name"] = "Changed Report"
    changed["pages"][0]["visuals"][0]["title"] = "Changed title"
    write(ctx.run_dir / "04_spec.draft.json", changed)
    return ctx, tool


def _assert_rolled_back(ctx, before, out):
    assert out.startswith("ERROR") and "OSError" in out, out
    assert _canonical(ctx.run_dir) == before
    assert not [p for p in ctx.run_dir.iterdir() if p.name.startswith(".mstr2pbi-build")]


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5])
def test_compile_commit_rolls_back_when_a_replace_fails(tmp_path, monkeypatch, fail_at):
    from mstr2pbi.agent import tools as T
    ctx, tool = _compiled_ctx(tmp_path)
    before = _canonical(ctx.run_dir)
    real, calls = T.os.replace, []

    def flaky(src, dst):
        calls.append((src, dst))
        if len(calls) == fail_at:
            raise OSError("injected replace failure")
        return real(src, dst)

    monkeypatch.setattr(T.os, "replace", flaky)
    _assert_rolled_back(ctx, before, tool.invoke({"spec_path": "/04_spec.draft.json"}))


@pytest.mark.parametrize("name", ["04_spec.json", "validation.json", "validation.txt"])
def test_compile_commit_rolls_back_when_a_write_fails(tmp_path, monkeypatch, name):
    from mstr2pbi.agent import tools as T
    ctx, tool = _compiled_ctx(tmp_path)
    before = _canonical(ctx.run_dir)
    real = T._write_text

    def flaky(c, rel, text):
        if rel.endswith(name):
            raise OSError("injected write failure")
        return real(c, rel, text)

    monkeypatch.setattr(T, "_write_text", flaky)
    _assert_rolled_back(ctx, before, tool.invoke({"spec_path": "/04_spec.draft.json"}))


def test_compile_commit_still_replaces_everything_on_success(tmp_path):
    ctx, tool = _compiled_ctx(tmp_path)
    before = _canonical(ctx.run_dir)
    assert "0 error(s)" in tool.invoke({"spec_path": "/04_spec.draft.json"})
    after = _canonical(ctx.run_dir)
    assert after != before
    assert b"Changed Report" in after["04_spec.json"]
    assert not [p for p in ctx.run_dir.iterdir() if p.name.startswith(".mstr2pbi-build")]


# ---------------------------------------------------------------- I4 general-purpose subagent
@pytest.mark.parametrize("interactive", [False, True])
def test_no_subagent_can_reach_the_full_budget_compile_tool(tmp_path, monkeypatch, interactive):
    import deepagents.middleware.subagents as dsub
    from test_agent import ScriptedChatModel

    from mstr2pbi.agent import build as B
    from mstr2pbi.agent.tools import MAX_COMPILE_ATTEMPTS
    built, seen = [], {}
    real_build_tools, real_create = B.build_tools, dsub.create_agent

    def rec_tools(*a, **k):
        built.extend(real_build_tools(*a, **k))
        return built

    def rec_create(model, **kw):
        seen[kw["name"]] = list(kw["tools"])
        return real_create(model, **kw)

    monkeypatch.setattr(B, "build_tools", rec_tools)
    monkeypatch.setattr(dsub, "create_agent", rec_create)
    ctx = make_ctx(tmp_path)
    B.build_agent(ctx.settings, ctx, interactive=interactive, model=ScriptedChatModel(script=[]))
    full = next(t for t in built if t.name == "compile_pbip_from_spec")
    assert "general-purpose" in seen and len(seen) == 6, sorted(seen)
    for name, tools in seen.items():
        assert all(t is not full for t in tools), name
    gp = {t.name: t for t in seen["general-purpose"]}
    assert "compile_pbip_from_spec" in gp and "finalize_mapping" not in gp
    assert not {"ask_user", "confirm_mapping"} & set(gp)
    # the general-purpose compile tool is the capped one: it stops one attempt short
    write(ctx.run_dir / "04_spec.draft.json", draft_spec())
    for _ in range(MAX_COMPILE_ATTEMPTS - 1):
        assert "0 error(s)" in gp["compile_pbip_from_spec"].invoke({"spec_path": "/04_spec.draft.json"})
    assert "attempt limit" in gp["compile_pbip_from_spec"].invoke({"spec_path": "/04_spec.draft.json"})
    assert "0 error(s)" in full.invoke({"spec_path": "/04_spec.draft.json"})


# ---------------------------------------------------------------- I8 zero-width redaction
@pytest.mark.parametrize("zw", ["​", "‌", "‍", "⁠", "﻿"])
def test_zero_width_chars_do_not_evade_report_redaction(tmp_path, zw):
    from test_report import make_run, text
    run = make_run(tmp_path, notes=f"Connection: pass{zw}word=hunter2 and to{zw}ken: abc123xyz\n")
    t = text(run)
    assert "hunter2" not in t and "abc123xyz" not in t
    assert zw not in t


# ---------------------------------------------------------------- I9 Authorization redaction
@pytest.mark.parametrize("text,leak", [
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
    ("authorization: basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
    ("Authorization: Bearer abc.def-123", "abc.def-123"),
    ("Authorization: Negotiate YIIGhgYJKoZIhvcSAQICAQBu", "YIIGhgYJKoZIhvcSAQICAQBu"),
    ("Authorization=Digest username=u, response=6629fae49393a053", "6629fae49393a053"),
    ("headers {'Authorization': 'Basic dXNlcjpwYXNz'}", "dXNlcjpwYXNz"),
    ('{"Authorization": "Bearer tok.en-123"}', "tok.en-123"),
    ('"{\\"Authorization\\": \\"Basic dXNlcjpwYXNz\\"}"', "dXNlcjpwYXNz"),
    ("X-MSTR-AuthToken: 1a2b3c4d5e6f", "1a2b3c4d5e6f"),
    ("{'X-MSTR-AuthToken': '1a2b3c4d5e6f'}", "1a2b3c4d5e6f"),
    ('{"x-mstr-authtoken": "1a2b3c4d5e6f"}', "1a2b3c4d5e6f"),
    ("x-mstr-authtoken=1a2b3c4d5e6f", "1a2b3c4d5e6f"),
    ("GET /cb?access_token=at-SECRET-1&state=x", "at-SECRET-1"),
    ("id_token=eyJhbGciOi.eyJzdWIi.sig", "eyJhbGciOi"),
    ("refresh_token: rt-SECRET-3", "rt-SECRET-3"),
    ('{"access_token": "at-SECRET-1", "token_type": "Bearer"}', "at-SECRET-1"),
    ('{"id_token":"it-SECRET-2","refresh_token":"rt-SECRET-3"}', "SECRET"),
    ('body "{\\"access_token\\":\\"at-SECRET-1\\",\\"expires_in\\":300}"', "at-SECRET-1"),
    ('{\\"refresh_token\\": \\"rt-SECRET-3\\"}', "rt-SECRET-3"),
])
def test_redacting_filter_masks_credentials(text, leak):
    from mstr2pbi import cli
    out = cli.RedactingFilter([]).scrub(text)
    assert leak not in out, out
    assert "***" in out


def test_redacting_filter_keeps_surrounding_text():
    from mstr2pbi import cli
    flt = cli.RedactingFilter([])
    assert flt.scrub("GET /cb?access_token=abc&state=xyz") == "GET /cb?access_token=***&state=xyz"
    assert flt.scrub('{"access_token": "abc", "expires_in": 300}') == \
        '{"access_token": "***", "expires_in": 300}'
    assert flt.scrub("Authorization: Basic abc== next") == "Authorization: *** next"
    assert flt.scrub("no credentials here") == "no credentials here"


# ---------------------------------------------------------------- I6 MSTR retries
import requests  # noqa: E402
import responses  # noqa: E402
from test_mstr import BASE, DOSSIER, _login, _settings  # noqa: E402

from mstr2pbi.sources.mstr import MstrClient, MstrHttpError, normalize_dossier  # noqa: E402


def _client(sleeps):
    return MstrClient(_settings(), sleep=sleeps.append)


@pytest.mark.parametrize("status", [429, 502, 503, 504])
@responses.activate
def test_get_retries_transient_status_then_succeeds(status):
    _login(responses)
    url = f"{BASE}/objects/{DOSSIER}"
    responses.add(responses.GET, url, status=status)
    responses.add(responses.GET, url, status=status)
    responses.add(responses.GET, url, json={"id": DOSSIER})
    sleeps = []
    assert _client(sleeps).get_object("dossier", DOSSIER)["id"] == DOSSIER
    assert sleeps == [1, 2]


@responses.activate
def test_get_retries_are_bounded_and_raise_the_last_status():
    _login(responses)
    url = f"{BASE}/objects/{DOSSIER}"
    for _ in range(10):
        responses.add(responses.GET, url, status=503)
    sleeps = []
    with pytest.raises(MstrHttpError) as ei:
        _client(sleeps).get_object("dossier", DOSSIER)
    assert ei.value.status == 503
    assert sleeps == [1, 2, 4]
    assert sum(1 for c in responses.calls if c.request.method == "GET") == 4


@responses.activate
def test_get_honours_retry_after_with_a_cap():
    _login(responses)
    url = f"{BASE}/objects/{DOSSIER}"
    responses.add(responses.GET, url, status=429, headers={"Retry-After": "7"})
    responses.add(responses.GET, url, status=429, headers={"Retry-After": "3600"})
    responses.add(responses.GET, url, status=503, headers={"Retry-After": "soon"})
    responses.add(responses.GET, url, json={"id": DOSSIER})
    sleeps = []
    _client(sleeps).get_object("dossier", DOSSIER)
    assert sleeps == [7, 30, 4]


@pytest.mark.parametrize("exc", [requests.ConnectionError("conn reset"),
                                 requests.Timeout("read timed out")])
@responses.activate
def test_get_retries_timeouts_and_connection_errors(exc):
    _login(responses)
    url = f"{BASE}/objects/{DOSSIER}"
    responses.add(responses.GET, url, body=exc)
    responses.add(responses.GET, url, json={"id": DOSSIER})
    sleeps = []
    assert _client(sleeps).get_object("dossier", DOSSIER)["id"] == DOSSIER
    assert sleeps == [1]


@responses.activate
def test_non_transient_status_is_not_retried():
    _login(responses)
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}", status=404)
    sleeps = []
    with pytest.raises(MstrHttpError):
        _client(sleeps).get_object("dossier", DOSSIER)
    assert sleeps == []


@responses.activate
def test_instance_creation_post_is_never_retried():
    _login(responses)
    responses.add(responses.POST, f"{BASE}/dossiers/{DOSSIER}/instances", status=503)
    responses.add(responses.POST, f"{BASE}/dossiers/{DOSSIER}/instances", status=201,
                  json={"mid": "INST"})
    sleeps = []
    with pytest.raises(MstrHttpError):
        _client(sleeps)._create_instance(DOSSIER)
    assert sleeps == []
    assert sum(1 for c in responses.calls if "/instances" in c.request.url) == 1


def _viz_dossier():
    return {"id": DOSSIER, "name": "D", "datasets": [],
            "chapters": [{"key": "K1", "name": "C", "pages": [{
                "key": "K2", "name": "P",
                "visualizations": [{"key": "V1", "name": "Sales by region",
                                    "visualizationType": "grid"}]}]}]}


@pytest.mark.parametrize("failure", ["status", "timeout"])
@responses.activate
def test_viz_fetch_failure_after_retries_is_recorded_not_silent(failure, tmp_path):
    _login(responses)
    responses.add(responses.GET, f"{BASE}/v2/dossiers/{DOSSIER}/definition", json=_viz_dossier())
    responses.add(responses.POST, f"{BASE}/dossiers/{DOSSIER}/instances", status=201,
                  json={"mid": "INST"})
    responses.add(responses.GET, f"{BASE}/dossiers/{DOSSIER}/instances/INST", json={})
    vurl = f"{BASE}/v2/dossiers/{DOSSIER}/instances/INST/chapters/K1/visualizations/V1"
    for _ in range(4):
        if failure == "status":
            responses.add(responses.GET, vurl, status=503)
        else:
            responses.add(responses.GET, vurl, body=requests.Timeout("read timed out"))
    responses.add(responses.GET, f"{BASE}/documents/{DOSSIER}/prompts", json=[])
    sleeps = []
    bundle = _client(sleeps).get_dossier_definition(DOSSIER)
    assert sleeps == [1, 2, 4]
    assert [e for e in bundle["errors"] if e.startswith("visualization V1:")]
    assert "V1" in bundle["visualization_errors"]
    v = normalize_dossier(bundle).pages[0].visuals[0]
    assert v.raw["binding_missing"] is True
    assert v.raw["fetch_error"]
    # ... and it is flagged in REPORT.md
    from test_report import make_run
    from mstr2pbi.report import render_report
    run = make_run(tmp_path)
    (run / "01_dossier.json").write_text(normalize_dossier(bundle).model_dump_json(),
                                         encoding="utf-8")
    report = render_report(run).read_text(encoding="utf-8")
    assert "MSTR fetch error" in report and "V1" in report


# ---------------------------------------------------------------- I2 CLI hardening
from cli_fakes import DOSSIER_ID, SENTINEL, Harness, e2e_script  # noqa: E402

from mstr2pbi import cli  # noqa: E402

LEAKY = f"boom {SENTINEL}-x at mysql.example password=hunter2"


def _leaky(exc_cls=RuntimeError):
    def raiser(*a, **k):
        raise exc_cls(LEAKY)
    return raiser


def _assert_safe(res):
    for bad in (SENTINEL, "mysql.example", "hunter2", "Traceback", "boom"):
        assert bad not in res.output, bad


@pytest.fixture
def h(monkeypatch, tmp_path):
    return Harness(monkeypatch, tmp_path)


def test_typer_app_has_pretty_exceptions_disabled():
    assert cli.app.pretty_exceptions_enable is False
    assert cli.app.pretty_exceptions_show_locals is False


def test_typer_pinned():
    import tomllib
    from pathlib import Path
    deps = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml")
                         .read_text())["project"]["dependencies"]
    assert "typer>=0.12" in deps


def test_oserror_from_prepare_run_dir_is_short_and_exits_1(h, monkeypatch):
    monkeypatch.setattr(cli, "prepare_run_dir", _leaky(OSError))
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 1, res.output
    assert "Unexpected error (OSError)" in res.stderr
    _assert_safe(res)
    assert "mstr.logout" in h.log


def test_oserror_from_archive_rename_is_short_and_exits_1(h, monkeypatch):
    import pathlib
    (h.runs / "Sales Dossier").mkdir(parents=True)
    (h.runs / "Sales Dossier" / "old.txt").write_text("x")
    monkeypatch.setattr(pathlib.Path, "rename", _leaky(PermissionError))
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 1, res.output
    assert "Unexpected error (PermissionError)" in res.stderr
    _assert_safe(res)


def test_unexpected_error_after_run_dir_exits_5_and_still_reports(h, monkeypatch):
    monkeypatch.setattr(cli, "RunContext", _leaky())
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 5, res.output
    assert "Unexpected error (RuntimeError)" in res.output
    _assert_safe(res)
    [run_dir] = h.run_dirs()
    assert (run_dir / "REPORT.md").is_file()
    assert {"mstr.logout", "snowflake.close", "mysql.close"} <= set(h.log)


def test_failing_render_report_is_reported_and_other_post_steps_run(h, monkeypatch):
    h.script = e2e_script()
    monkeypatch.setattr(cli, "render_report", _leaky(OSError))
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 0, res.output  # the PBIP itself is fine
    assert "REPORT.md could not be written (OSError)" in res.output
    _assert_safe(res)
    [run_dir] = h.run_dirs()
    assert (run_dir / "validation.json").is_file()
    assert "Result:" in res.stdout


def test_failing_validate_pbip_is_reported_and_report_still_rendered(h, monkeypatch):
    h.script = e2e_script()
    monkeypatch.setattr(cli, "validate_pbip", _leaky())
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 4, res.output
    assert "Validation failed (RuntimeError)" in res.output
    _assert_safe(res)
    [run_dir] = h.run_dirs()
    assert (run_dir / "REPORT.md").is_file()
    assert "Validation failed (RuntimeError)" in (run_dir / "report_notes.md").read_text()


def test_preflight_unexpected_error_is_short(h, monkeypatch):
    monkeypatch.setattr(cli, "_check_llm", _leaky())
    res = h.run("preflight")
    assert res.exit_code == 1, res.output
    assert "Unexpected error (RuntimeError)" in res.output
    _assert_safe(res)


# ---------------------------------------------------------------- b) source timeouts
def test_mysql_read_and_write_timeouts(monkeypatch, tmp_path):
    import pymysql
    from test_agent import make_settings

    from mstr2pbi.sources.mysql import MysqlMetadata
    seen = {}

    class Conn:
        def close(self):
            pass

    monkeypatch.setattr(pymysql, "connect", lambda **kw: seen.update(kw) or Conn())
    s = make_settings()
    assert s.mysql.read_timeout == 120
    MysqlMetadata(s)._connection()
    assert seen["read_timeout"] == 120 and seen["write_timeout"] == 120
    s.mysql.read_timeout = 45
    seen.clear()
    MysqlMetadata(s)._connection()
    assert seen["read_timeout"] == 45 and seen["write_timeout"] == 45


def test_snowflake_login_and_network_timeouts(monkeypatch):
    import snowflake.connector
    from test_agent import make_settings

    from mstr2pbi.sources import snowflake as sfmod
    seen = {}
    monkeypatch.setattr(sfmod, "_private_key_der", lambda pem, pw: b"der")
    monkeypatch.setattr(snowflake.connector, "connect", lambda **kw: seen.update(kw) or object())
    s = make_settings()
    assert (s.snowflake.login_timeout, s.snowflake.network_timeout) == (60, 120)
    sfmod.SnowflakeMetadata(s)._connection()
    assert seen["login_timeout"] == 60 and seen["network_timeout"] == 120
    s.snowflake.login_timeout, s.snowflake.network_timeout = 15, 300
    seen.clear()
    sfmod.SnowflakeMetadata(s)._connection()
    assert seen["login_timeout"] == 15 and seen["network_timeout"] == 300


def test_timeout_settings_load_from_yaml_and_creds(tmp_path):
    from cli_fakes import write_config

    from mstr2pbi.config import load_settings
    cfg, creds = write_config(tmp_path)
    s = load_settings(cfg, creds)  # old files without the new keys still load
    assert s.mysql.read_timeout == 120 and s.snowflake.login_timeout == 60
    cfg.write_text(cfg.read_text() + "mysql:\n  read_timeout: 30\n"
                   "snowflake:\n  login_timeout: 20\n  network_timeout: 90\n")
    s = load_settings(cfg, creds)
    assert s.mysql.read_timeout == 30
    assert (s.snowflake.login_timeout, s.snowflake.network_timeout) == (20, 90)


# ---------------------------------------------------------------- c) find_dossier strips input
@pytest.mark.parametrize("arg", [f"  {DOSSIER}  ", f"{DOSSIER}\n", f"\t{DOSSIER.lower()}\r\n"])
@responses.activate
def test_find_dossier_strips_id_whitespace(arg):
    _login(responses)
    responses.add(responses.GET, f"{BASE}/objects/{DOSSIER}", json={"id": DOSSIER})
    assert MstrClient(_settings()).find_dossier(arg) == DOSSIER


@responses.activate
def test_find_dossier_strips_name_whitespace():
    from responses import matchers
    _login(responses)
    responses.add(responses.GET, f"{BASE}/searches/results",
                  json={"result": [{"id": "X" * 32, "name": "Sales Overview", "subtype": 14081}]},
                  match=[matchers.query_param_matcher(
                      {"name": "Sales Overview", "pattern": "2", "type": "55", "limit": "200"})])
    assert MstrClient(_settings()).find_dossier("  Sales Overview \n") == "X" * 32


# ---------------------------------------------------------------- d) config encoding
def test_config_and_creds_are_read_as_utf8(tmp_path, monkeypatch):
    import pathlib

    from cli_fakes import write_config

    from mstr2pbi.config import load_settings
    cfg, creds = write_config(tmp_path)
    calls = []
    real = pathlib.Path.read_text

    def spy(self, *a, **k):
        calls.append((self.name, k.get("encoding", a[0] if a else None)))
        return real(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", spy)
    load_settings(cfg, creds)
    names = {n for n, _ in calls}
    assert {"config.yaml", "mstr_creds.json", "snowflake_creds.json", "mysql_creds.json"} <= names
    assert all(enc == "utf-8" for _, enc in calls), calls


# ---------------------------------------------------------------- e) no absolute paths in issues
def test_validator_issues_never_hold_absolute_paths(tmp_path, monkeypatch):
    from mstr2pbi import validate as V
    pbip = tmp_path / "deep" / "Report.pbip"
    pbip.parent.mkdir()
    pbip.write_text("{}", encoding="utf-8")

    def boom_init(self, p):
        raise OSError(f"[Errno 13] Permission denied: '{p}'")

    monkeypatch.setattr(V._Run, "__init__", boom_init)
    [issue] = V.validate_pbip(pbip)
    assert issue.path == "Report.pbip"
    assert str(tmp_path) not in issue.message and str(tmp_path) not in issue.path


def test_validator_internal_error_message_has_no_absolute_path(tmp_path, monkeypatch):
    import os

    from mstr2pbi import validate as V
    pbip = tmp_path / "Report.pbip"
    pbip.write_text("{}", encoding="utf-8")
    real = os.path.realpath(tmp_path)

    def boom(self):
        raise OSError(f"[Errno 13] Permission denied: '{real}/Report.SemanticModel/x.tmdl'")

    monkeypatch.setattr(V._Run, "run", boom)
    issues = V.validate_pbip(pbip)
    assert issues and all(str(tmp_path) not in i.message and real not in i.message
                          for i in issues), issues
    assert any("Report.SemanticModel/x.tmdl" in i.message for i in issues)


def test_validator_cannot_read_file_issue_has_no_absolute_path(tmp_path):
    import os

    from mstr2pbi import validate as V
    pbip = tmp_path / "Report.pbip"
    pbip.write_text('{"artifacts": [{"report": {"path": "Report.Report"}}]}', encoding="utf-8")
    (tmp_path / "Report.Report").mkdir()
    (tmp_path / "Report.Report" / "definition.pbir").mkdir()  # unreadable as a file
    issues = V.validate_pbip(pbip)
    real = os.path.realpath(tmp_path)
    for i in issues:
        assert str(tmp_path) not in i.message and real not in i.message, i
        assert not i.path.startswith("/"), i


# ---------------------------------------------------------------- f) viz skill measure rule
def test_viz_skill_says_value_roles_are_measures():
    from mstr2pbi.agent.build import SKILLS_DIR
    text = (SKILLS_DIR / "mstr-viz-to-powerbi" / "SKILL.md").read_text(encoding="utf-8")
    assert "must be MEASURES" in text
    assert "column refs belong only in the Category/Group/Rows roles" in text


# ---------------------------------------------------------------- h) LLM header settings
@pytest.mark.parametrize("field", ["account_id", "app_name"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_get_llm_refuses_empty_digitalai_headers(field, value):
    from test_agent import make_settings

    from mstr2pbi.llm.client import PreflightError, get_llm
    s = make_settings()
    setattr(s.llm, field, value)
    with pytest.raises(PreflightError) as ei:
        get_llm(s)
    assert f"llm.{field}" in str(ei.value)


@pytest.mark.parametrize("cmd,code", [(("preflight",), 1), (("migrate", DOSSIER_ID), 6)])
def test_cli_fails_clearly_on_empty_account_id(h, monkeypatch, cmd, code):
    from mstr2pbi.llm.client import get_llm
    monkeypatch.setattr(cli, "get_llm", get_llm)
    h.cfg.write_text(h.cfg.read_text().replace("account_id: acc", "account_id: ''"))
    res = h.run(*cmd)
    assert res.exit_code == code, res.output
    assert "llm.account_id" in res.output
    assert not h.source_touched()


# ---------------------------------------------------------------- a) server-supplied name
def test_dossier_name_and_run_folder_are_cleaned_before_logging(h):
    from cli_fakes import SECRETS
    h.dossier_name = f"Sales\x1b[2J‮ {SECRETS['mstr']} ​Q1"
    res = h.run("migrate", DOSSIER_ID)
    assert res.exit_code == 5, res.output
    for bad in ("\x1b", "‮", "​", SENTINEL):
        assert bad not in res.output, repr(bad)
    assert "resolved (Sales" in res.stderr
