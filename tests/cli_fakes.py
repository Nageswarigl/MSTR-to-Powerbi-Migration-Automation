"""Offline harness for the CLI tests (Task 12): fake sources, a scripted chat model that
drives the REAL compiled Deep Agents graph, and config/creds files with sentinel secrets.

Not a test module (no ``test_`` prefix); imported by test_cli.py and test_e2e_offline.py.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from typer.testing import CliRunner

from mstr2pbi import cli
from mstr2pbi.sources._sql import ColumnInfo, ColumnProfile, ObjectInfo, SourceError
from mstr2pbi.sources.mstr import AmbiguousDossierError, DossierNotFoundError, MstrError

FIXTURES = Path(__file__).parent / "fixtures"
DOSSIER_ID = "0123456789ABCDEF0123456789ABCDEF"

# Fake secret values (sentinels). Every one contains "S3NTINEL".
SECRETS = {
    "mstr": "S3NTINEL-mstr-pass",
    "sf_key": "-----BEGIN PRIVATE KEY-----\nS3NTINELKEYLINEabcdefgh\n-----END PRIVATE KEY-----",
    "sf_pass": "S3NTINEL-sf-passphrase",
    "mysql": "S3NTINEL-mysql-\"pa\\\\ss",
    "llm": "S3NTINEL-llm-secret",
}
SENTINEL = "S3NTINEL"


def write_config(tmp_path: Path) -> tuple[Path, Path]:
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "mstr_creds.json").write_text(json.dumps({
        "url": "https://mstr.example/MicroStrategy/servlet/mstrWeb",
        "username": "mstr-user", "password": SECRETS["mstr"]}))
    (creds / "snowflake_creds.json").write_text(json.dumps({
        "account": "acct", "user": "sf-user", "schema": "ANALYTICS",
        "private_key": SECRETS["sf_key"], "passphrase": SECRETS["sf_pass"]}))
    (creds / "mysql_creds.json").write_text(json.dumps({
        "host": "mysql.example", "port": 3306, "database": "datamart", "user": "my-user",
        "password": SECRETS["mysql"]}))
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "mstr:\n  project_id: P1\n"
        "llm:\n  platform_url: https://platform.example\n"
        "  llm_service_url: https://llm.example/v1\n  account_id: acc\n  app_name: app\n"
        "sampling:\n  profiles: true\n  sample_rows: 0\n")
    return cfg, creds


# ---------------------------------------------------------------- scripted model
class ScriptedChatModel(BaseChatModel):
    """Returns scripted AIMessages in order; an Exception item is raised instead."""

    script: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        msg = self.script.pop(0) if self.script else AIMessage(content="done")
        if isinstance(msg, Exception):
            raise msg
        return ChatResult(generations=[ChatGeneration(message=msg)])


def call(name: str, i: int, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{i}"}])


PING = call("ping", 0, value="pong")

MAPPING_DRAFT = [
    {"mstr_id": "A1", "mstr_name": "Region",
     "snowflake": {"table": "V_SALES", "column": "REGION"},
     "mysql": {"table": "sales", "column": "region"}, "confidence": "high",
     "evidence": ["lineage: A1 -> V_SALES.REGION", "name: region"]},
    {"mstr_id": "M1", "mstr_name": "Revenue", "snowflake": None,
     "mysql": {"table": "sales", "column": "amount"}, "confidence": "medium",
     "evidence": ["name: amount"]},
]

SPEC_DRAFT = {
    "name": "Sales Dossier",
    "tables": [{"name": "sales", "role": "flat", "columns": [
        {"name": "region", "data_type": "varchar(50)", "source_column": "region"},
        {"name": "amount", "data_type": "decimal(18,2)", "source_column": "amount"}]}],
    "measures": [{"name": "Total Amount", "table": "sales", "dax": "SUM('sales'[amount])",
                  "source_mstr_id": "M1"}],
    "pages": [{"key": "p1", "name": "Overview", "visuals": [
        {"key": "v1", "kind": "bar_chart", "title": "By region",
         "position": {"x": 0, "y": 0, "width": 600, "height": 350},
         "bindings": {"category": [{"table": "sales", "column": "region"}],
                      "values": [{"measure": "Total Amount"}]}}]}],
    "flags": [],
}


def e2e_script(final: str = "Migration complete.") -> list:
    """A complete autonomous migration driven through the real agent tools."""
    return [
        call("mstr_get_dossier", 1, dossier_id=DOSSIER_ID),
        call("mstr_get_lineage", 2, dossier_id=DOSSIER_ID),
        call("mstr_get_object", 3, object_type="metric", object_id="M1"),
        call("mysql_list_tables", 4),
        call("mysql_describe", 5, table="sales"),
        call("write_file", 6, file_path="/03_mapping.draft.json",
             content=json.dumps(MAPPING_DRAFT)),
        call("finalize_mapping", 7, draft_path="/03_mapping.draft.json"),
        call("write_file", 8, file_path="/04_spec.draft.json", content=json.dumps(SPEC_DRAFT)),
        call("compile_pbip_from_spec", 9, spec_path="/04_spec.draft.json"),
        call("write_file", 10, file_path="/report_notes.md",
             content="# Notes\nAll mapped by name and lineage."),
        AIMessage(content=final),
    ]


# ---------------------------------------------------------------- fake sources
class FakeMstr:
    def __init__(self, settings, h: "Harness"):
        self.h = h
        h.log.append("mstr.init")

    def login(self):
        self.h.log.append("mstr.login")
        # simulates a library logging a credential by accident: the CLI's redaction
        # filter (safety net) must scrub it from every handler
        logging.getLogger("mstr2pbi.sources.mstr").info(
            "login with %s; header Authorization: Bearer abc.def", SECRETS["mstr"])
        if self.h.mstr_login_error is not None:
            raise self.h.mstr_login_error

    def logout(self):
        self.h.log.append("mstr.logout")

    def find_dossier(self, id_or_name: str) -> str:
        self.h.log.append("mstr.find_dossier")
        if self.h.ambiguous:
            raise AmbiguousDossierError(id_or_name, [("AAAA0000AAAA0000AAAA0000AAAA0001", "Sales"),
                                                     ("BBBB0000BBBB0000BBBB0000BBBB0002", "Sales")])
        if self.h.not_found:
            raise DossierNotFoundError(f"No dossier named {id_or_name!r} in the project")
        return DOSSIER_ID

    def get_object(self, type: str, id: str) -> dict:  # noqa: A002
        # leaks a secret on purpose: tools must redact it
        return {"id": id, "type": type, "name": self.h.dossier_name if id == DOSSIER_ID else "Revenue",
                "connection": f"user=mstr-user;password={SECRETS['mstr']}"}

    def get_dossier_definition(self, dossier_id: str) -> dict:
        return json.loads((FIXTURES / "mstr" / "dossier_a.json").read_text(encoding="utf-8"))

    def get_lineage(self, dossier_id: str) -> dict:
        sql = "select a.REGION, sum(b.AMOUNT) from ANALYTICS.V_SALES b group by a.REGION"
        return {"datasets": [{"id": "DS1", "name": "Sales DS", "sql": sql, "columns": [],
                              "attributes": [{"id": "A1", "name": "Region", "forms": [
                                  {"id": "F1", "name": "DESC", "column": "REGION"}]}],
                              "metrics": [{"id": "M1", "name": "Revenue", "column": "AMOUNT"}]}]}


class FakeSnowflake:
    def __init__(self, settings, h: "Harness"):
        self.h = h
        h.log.append("snowflake.init")

    def list_objects(self, schema=None):
        if self.h.snowflake_error is not None:
            raise self.h.snowflake_error
        return [ObjectInfo("V_SALES", "view")]

    def describe(self, name):
        return [ColumnInfo("REGION", "TEXT", True), ColumnInfo("AMOUNT", "NUMBER(18,2)", True)]

    def view_ddl(self, name):
        return "create or replace view V_SALES as select * from RAW.SALES"

    def close(self):
        self.h.log.append("snowflake.close")


class FakeMysql:
    def __init__(self, settings, h: "Harness"):
        self.h, self.settings = h, settings
        h.log.append("mysql.init")
        self.tables = {"sales": [ColumnInfo("region", "varchar(50)", True),
                                 ColumnInfo("amount", "decimal(18,2)", True)]}

    def list_tables(self):
        if self.h.mysql_error is not None:
            raise self.h.mysql_error
        return list(self.tables)

    def describe(self, table):
        if table not in self.tables:
            raise SourceError("table not found")
        return list(self.tables[table])

    def profile(self, table, column):
        return ColumnProfile(3, "aa", "zz", 0.0)

    def sample(self, table, limit):
        return []

    def close(self):
        self.h.log.append("mysql.close")


def mysql_operational_error() -> SourceError:
    """A SourceError as raised by MysqlMetadata for a refused connection (host in the cause)."""
    class OperationalError(Exception):
        pass
    try:
        try:
            raise OperationalError("(2003, \"Can't connect to MySQL server on 'mysql.example'\")")
        except Exception:
            raise SourceError("MySQL connection failed (OperationalError)") from None
    except SourceError as exc:
        return exc


# ---------------------------------------------------------------- harness
class Harness:
    def __init__(self, monkeypatch, tmp_path: Path):
        self.tmp = tmp_path
        self.log: list[str] = []
        self.script: list = []
        self.ping_ok = True
        self.ambiguous = False
        self.not_found = False
        self.dossier_name = "Sales Dossier"
        self.mstr_login_error: Exception | None = None
        self.snowflake_error: Exception | None = None
        self.mysql_error: Exception | None = None
        monkeypatch.chdir(tmp_path)
        self.cfg, self.creds = write_config(tmp_path)
        monkeypatch.setenv("PLATFORM_LOGIN_ID", "cid")
        monkeypatch.setenv("PLATFORM_LOGIN_SECRET", SECRETS["llm"])
        monkeypatch.setattr(cli, "MstrClient", lambda s, *a, **k: FakeMstr(s, self))
        monkeypatch.setattr(cli, "SnowflakeMetadata", lambda s, *a, **k: FakeSnowflake(s, self))
        monkeypatch.setattr(cli, "MysqlMetadata", lambda s, *a, **k: FakeMysql(s, self))
        monkeypatch.setattr(cli, "get_llm", self._llm)

    def _llm(self, settings, *a: Any, **k: Any) -> ScriptedChatModel:
        self.log.append("llm.init")
        first = PING if self.ping_ok else AIMessage(content="I will not call tools.")
        return ScriptedChatModel(script=[first] + list(self.script))

    def run(self, *args: str, input: str | None = None):
        argv = list(args) + ["--config", str(self.cfg), "--creds-dir", str(self.creds)]
        return CliRunner().invoke(cli.app, argv, input=input)

    @property
    def runs(self) -> Path:
        return self.tmp / "runs"

    def run_dirs(self) -> list[Path]:
        return sorted(p for p in self.runs.iterdir() if p.is_dir()) if self.runs.is_dir() else []

    def source_touched(self) -> bool:
        return any(e.split(".")[0] in ("mstr", "snowflake", "mysql") for e in self.log)
