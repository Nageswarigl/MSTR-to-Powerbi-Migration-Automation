"""Tests for the Deep Agents wiring (Task 10): tools, subagents, skills, build.

Everything is offline: sources are fakes and the chat model is a scripted fake that
emits pre-defined tool calls.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from mstr2pbi.agent import SUBAGENTS, RunContext, build_agent, build_tools
from mstr2pbi.agent.build import (
    SKILLS_DIR, build_backend, run_agent,
)
from mstr2pbi.agent.tools import (
    INLINE_LIMIT, binding_ref, load_spec_draft,
)
from mstr2pbi.config import (
    LlmSettings, MstrSettings, MysqlSettings, SamplingSettings, Settings, SnowflakeSettings,
)
from mstr2pbi.models import ReportSpec, col_ref, measure_ref, read_json
from mstr2pbi.overrides import load_overrides
from mstr2pbi.sources._sql import ColumnInfo, ColumnProfile, SourceError
from mstr2pbi.validate import validate_pbip

FIXTURES = Path(__file__).parent / "fixtures"

SECRETS = {
    "mstr": "S3NTINEL-mstr-pass",
    "sf_key": "-----BEGIN PRIVATE KEY-----\nS3NTINELKEYLINEabcdefgh\n-----END PRIVATE KEY-----",
    "sf_pass": "S3NTINEL-sf-passphrase",
    "mysql": "S3NTINEL-mysql-\"pa\\\\ss",  # quote + backslash: JSON-escaped variant
    "llm": "S3NTINEL-llm-secret",
}
SENTINELS = ["S3NTINEL", "S3NTINELKEYLINEabcdefgh"]

TRICKY_TABLE = "Sales 'EU' [x]"
TRICKY_COL = "Amount ]1"


def make_settings(sample_rows: int = 0, profiles: bool = True) -> Settings:
    return Settings(
        mstr=MstrSettings(url="https://mstr.example/MicroStrategy/servlet/mstrWeb",
                          username="mstr-user", password=SECRETS["mstr"], project_id="P1"),
        snowflake=SnowflakeSettings(account="acct", user="sf-user", schema="ANALYTICS",
                                    private_key=SECRETS["sf_key"], passphrase=SECRETS["sf_pass"]),
        mysql=MysqlSettings(host="mysql.example", database="datamart", user="my-user",
                            password=SECRETS["mysql"]),
        llm=LlmSettings(platform_url="https://platform.example",
                        llm_service_url="https://llm.example/v1", account_id="acc",
                        app_name="app", platform_login_id="cid",
                        platform_login_secret=SECRETS["llm"]),
        sampling=SamplingSettings(profiles=profiles, sample_rows=sample_rows),
    )


# ---------------------------------------------------------------- fake sources
class FakeMstr:
    def __init__(self, leak: bool = False, fail: bool = False, big: bool = False):
        self.leak, self.fail, self.big = leak, fail, big

    def _maybe_fail(self):
        if self.fail:
            raise RuntimeError(f"HTTP 500 token={SECRETS['mstr']} password={SECRETS['mstr']}")

    def get_dossier_definition(self, dossier_id: str) -> dict:
        self._maybe_fail()
        return json.loads((FIXTURES / "mstr" / "dossier_a.json").read_text(encoding="utf-8"))

    def get_object(self, type: str, id: str) -> dict:  # noqa: A002
        self._maybe_fail()
        obj: dict[str, Any] = {"id": id, "type": type, "name": "Revenue"}
        if self.leak:
            obj["connection"] = f"user=mstr-user;password={SECRETS['mstr']}"
        if self.big:
            obj["expression"] = "x" * (INLINE_LIMIT * 3)
        return obj

    def get_lineage(self, dossier_id: str) -> dict:
        self._maybe_fail()
        sql = ("select a.REGION, sum(b.AMOUNT) from ANALYTICS.V_REGION a join "
               '"ANALYTICS"."V_SALES" b on a.ID = b.REGION_ID group by a.REGION')
        if self.leak:
            sql += f" -- {SECRETS['mysql']}"
        return {"datasets": [{"id": "DS1", "name": "Sales DS", "source_type": "custom_sql_free_form",
                              "sql": sql, "columns": [], "attributes": [
                                  {"id": "A1", "name": "Region", "forms": [
                                      {"id": "F1", "name": "DESC", "column": "REGION"}]}],
                              "metrics": [{"id": "M1", "name": "Revenue", "column": "AMOUNT"}]}]}


class FakeSnowflake:
    def __init__(self, leak: bool = False, fail: bool = False):
        self.leak, self.fail = leak, fail
        self.calls: list = []

    def _maybe_fail(self):
        if self.fail:
            raise SourceError(f"Snowflake failed key={SECRETS['sf_pass']}")

    def describe(self, name):
        self.calls.append(("describe", name))
        self._maybe_fail()
        cols = [ColumnInfo("REGION", "TEXT", True), ColumnInfo("AMOUNT", "NUMBER(18,2)", True)]
        if self.leak:
            cols.append(ColumnInfo(SECRETS["sf_pass"], "TEXT", True))
        return cols

    def view_ddl(self, name):
        self.calls.append(("view_ddl", name))
        self._maybe_fail()
        ddl = "create or replace view V_SALES as select * from RAW.SALES"
        if self.leak:
            ddl += f" /* {SECRETS['sf_key']} */"
        return ddl


class FakeMysql:
    def __init__(self, settings: Settings, leak: bool = False, fail: bool = False):
        self.settings, self.leak, self.fail = settings, leak, fail
        self.tables = {
            "sales": [ColumnInfo("region", "varchar(50)", True),
                      ColumnInfo("amount", "decimal(18,2)", True)],
            TRICKY_TABLE: [ColumnInfo("Région", "varchar(50)", True),
                           ColumnInfo(TRICKY_COL, "decimal(18,2)", True)],
        }

    def _maybe_fail(self):
        if self.fail:
            raise SourceError(f"MySQL connection failed password={SECRETS['mysql']}")

    def list_tables(self):
        self._maybe_fail()
        return list(self.tables) + ([SECRETS["mysql"]] if self.leak else [])

    def describe(self, table):
        self._maybe_fail()
        if table not in self.tables:
            raise SourceError("table not found")
        return list(self.tables[table])

    def profile(self, table, column):
        self._maybe_fail()
        if not self.settings.sampling.profiles:
            return ColumnProfile(None, None, None, None)
        mx = SECRETS["mysql"] if self.leak else "zz"
        return ColumnProfile(3, "aa", mx, 0.0)

    def sample(self, table, limit):
        self._maybe_fail()
        n = min(limit, self.settings.sampling.sample_rows)
        return [{"region": "East", "amount": 1}] * n


def make_ctx(tmp_path: Path, *, leak=False, fail=False, big=False, sample_rows=0,
             profiles=True, overrides=True) -> RunContext:
    settings = make_settings(sample_rows=sample_rows, profiles=profiles)
    run_dir = tmp_path / "runs" / "D1"
    run_dir.mkdir(parents=True)
    return RunContext(
        settings=settings, run_dir=run_dir,
        mstr=FakeMstr(leak=leak, fail=fail, big=big),
        snowflake=FakeSnowflake(leak=leak, fail=fail),
        mysql=FakeMysql(settings, leak=leak, fail=fail),
        overrides_path=(tmp_path / "overrides.yaml") if overrides else None,
    )


def tools_by_name(ctx, interactive=False):
    return {t.name: t for t in build_tools(ctx, interactive=interactive)}


# ---------------------------------------------------------------- scripted fake LLM
class ScriptedChatModel(BaseChatModel):
    """Returns scripted AIMessages in order (shared by orchestrator and subagents)."""

    script: list = []
    seen: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):  # tool schemas are irrelevant to the script
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(messages)
        msg = self.script.pop(0) if self.script else AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=msg)])


def call(name: str, i: int, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{i}"}])


def tool_messages(state) -> list[ToolMessage]:
    return [m for m in state["messages"] if isinstance(m, ToolMessage)]


def all_tool_calls(ctx) -> list[tuple[str, dict]]:
    """A representative invocation of every tool (incl. interactive ones)."""
    return [
        ("mstr_get_dossier", {"dossier_id": "D1"}),
        ("mstr_get_object", {"object_type": "metric", "object_id": "M1"}),
        ("mstr_get_lineage", {"dossier_id": "D1"}),
        ("snowflake_describe", {"name": "V_SALES", "schema_name": "ANALYTICS"}),
        ("snowflake_view_ddl", {"name": "V_SALES"}),
        ("mysql_list_tables", {}),
        ("mysql_describe", {"table": "sales"}),
        ("mysql_profile", {"table": "sales", "include_sample": True}),
        ("get_overrides", {}),
        ("finalize_mapping", {"draft_path": "/03_mapping.draft.json"}),
        ("compile_pbip_from_spec", {"spec_path": "/04_spec.draft.json"}),
        ("validate_pbip_tool", {"path": "/pbip"}),
        ("ask_user", {"question": "Which column holds revenue?"}),
        ("confirm_mapping", {"mstr_id": "M1", "mstr_name": "Revenue",
                             "mysql_table": "sales", "mysql_column": "amount"}),
    ]


DRAFT_MAPPING = [
    {"mstr_id": "A1", "mstr_name": "Region", "snowflake": {"table": "V_SALES", "column": "REGION"},
     "mysql": {"table": "sales", "column": "region"}, "confidence": "high",
     "evidence": ["lineage: A1 -> V_SALES.REGION", "name+type match sales.region"]},
    {"mstr_id": "M1", "mstr_name": "Revenue", "snowflake": None,
     "mysql": {"table": "sales", "column": "revenue_usd"}, "confidence": "medium",
     "evidence": ["name similarity"]},
]


def draft_spec(page_bindings=None) -> dict:
    return {
        "name": "Tiny Report",
        "tables": [{"name": TRICKY_TABLE, "role": "flat", "columns": [
            {"name": "Région", "data_type": "varchar(50)", "source_column": "Région"},
            {"name": TRICKY_COL, "data_type": "decimal(18,2)", "source_column": TRICKY_COL}]}],
        "measures": [{"name": "Total ]Amt", "table": TRICKY_TABLE,
                      "dax": "SUM('Sales ''EU'' [x]'[Amount ]]1])", "source_mstr_id": "M1"}],
        "pages": [{"key": "p1", "name": "Overview", "visuals": [
            {"key": "v1", "kind": "bar_chart", "title": "By region",
             "position": {"x": 0, "y": 0, "width": 400, "height": 300},
             "bindings": page_bindings or {
                 "category": [{"table": TRICKY_TABLE, "column": "Région"}],
                 "values": [{"measure": "Total ]Amt"}]}},
            {"key": "v2", "kind": "sankey_diagram", "title": "Flow", "placeholder": True,
             "position": {"x": 400, "y": 0, "width": 400, "height": 300}}]}],
        "flags": ["metric M9 not translatable: placeholder"],
    }


def write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


# ================================================================ tools
def test_tools_do_not_return_secrets(tmp_path):
    for leak, fail in ((True, False), (False, True)):
        ctx = make_ctx(tmp_path / f"{leak}{fail}", leak=leak, fail=fail, sample_rows=5)
        write(ctx.run_dir / "03_mapping.draft.json", DRAFT_MAPPING)
        write(ctx.run_dir / "04_spec.draft.json", draft_spec())
        tools = tools_by_name(ctx, interactive=True)
        outputs = []
        for name, args in all_tool_calls(ctx):
            out = tools[name].invoke(args)
            assert isinstance(out, str)
            outputs.append(out)
        blob = "\n".join(outputs)
        for s in SENTINELS + list(SECRETS.values()):
            assert s not in blob
        assert "Traceback" not in blob
        for p in ctx.run_dir.rglob("*"):
            if p.is_file() and p.suffix in (".json", ".txt", ".md", ".tmdl", ".pbip", ".pbir"):
                text = p.read_text(encoding="utf-8", errors="replace")
                for s in SENTINELS:
                    assert s not in text, p


def test_source_tools_return_error_strings_when_source_raises(tmp_path):
    ctx = make_ctx(tmp_path, fail=True)
    tools = tools_by_name(ctx)
    for name, args in all_tool_calls(ctx)[:8]:
        out = tools[name].invoke(args)
        assert out.startswith("ERROR"), (name, out)
        assert len(out) < 600
        assert "S3NTINEL" not in out


def test_large_result_goes_to_file_and_returns_path(tmp_path):
    ctx = make_ctx(tmp_path, big=True)
    out = tools_by_name(ctx)["mstr_get_object"].invoke({"object_type": "metric", "object_id": "M1"})
    assert len(out) < INLINE_LIMIT
    vpath = next(tok for tok in out.split() if tok.startswith("/sources/"))
    real = ctx.run_dir / vpath.lstrip("/").rstrip(".,;)")
    assert real.is_file()
    assert json.loads(real.read_text(encoding="utf-8"))["expression"].startswith("xxx")


def test_small_result_inline(tmp_path):
    ctx = make_ctx(tmp_path)
    out = tools_by_name(ctx)["mysql_describe"].invoke({"table": "sales"})
    assert "region" in out and "decimal(18,2)" in out


def test_mstr_get_dossier_writes_01_and_raw_bundle(tmp_path):
    ctx = make_ctx(tmp_path)
    out = tools_by_name(ctx)["mstr_get_dossier"].invoke({"dossier_id": "D1"})
    assert "/01_dossier.json" in out
    d = json.loads((ctx.run_dir / "01_dossier.json").read_text(encoding="utf-8"))
    assert d["pages"]
    assert list((ctx.run_dir / "sources").glob("*.json"))


def test_lineage_lists_candidate_views(tmp_path):
    ctx = make_ctx(tmp_path)
    out = tools_by_name(ctx)["mstr_get_lineage"].invoke({"dossier_id": "D1"})
    assert "ANALYTICS.V_REGION" in out and '"ANALYTICS"."V_SALES"' in out
    assert (ctx.run_dir / "sources" / "mstr_lineage.json").is_file()


def test_schema_tools_accumulate_02_schemas(tmp_path):
    ctx = make_ctx(tmp_path)
    tools = tools_by_name(ctx)
    tools["snowflake_describe"].invoke({"name": "V_SALES", "schema_name": "ANALYTICS"})
    tools["snowflake_view_ddl"].invoke({"name": "V_SALES", "schema_name": "ANALYTICS"})
    tools["mysql_list_tables"].invoke({})
    tools["mysql_describe"].invoke({"table": "sales"})
    tools["mysql_profile"].invoke({"table": "sales"})
    assert ctx.snowflake.calls[0] == ("describe", ("ANALYTICS", "V_SALES"))
    s = json.loads((ctx.run_dir / "02_schemas.json").read_text(encoding="utf-8"))
    sf = s["snowflake"]["ANALYTICS.V_SALES"]
    assert [c["name"] for c in sf["columns"]] == ["REGION", "AMOUNT"]
    assert "RAW.SALES" in sf["ddl"]
    assert s["mysql"]["database"] == "datamart"
    assert "sales" in s["mysql"]["tables"]
    assert s["mysql"]["columns"]["sales"][0]["name"] == "region"
    assert s["mysql"]["profiles"]["sales"]["amount"]["distinct"] == 3


def test_profile_honours_sampling_settings(tmp_path):
    ctx = make_ctx(tmp_path / "a", sample_rows=0)
    out = tools_by_name(ctx)["mysql_profile"].invoke({"table": "sales", "include_sample": True})
    assert "East" not in out and "sampling disabled" in out.lower()
    ctx = make_ctx(tmp_path / "b", sample_rows=2)
    out = tools_by_name(ctx)["mysql_profile"].invoke({"table": "sales", "include_sample": True})
    assert out.count("East") == 2
    ctx = make_ctx(tmp_path / "c", profiles=False)
    out = tools_by_name(ctx)["mysql_profile"].invoke({"table": "sales"})
    assert "profiling disabled" in out.lower()
    out = tools_by_name(ctx)["mysql_profile"].invoke({"table": "sales"})  # default: no sample
    assert "East" not in out


def test_tool_paths_cannot_escape_run_dir(tmp_path):
    ctx = make_ctx(tmp_path)
    secret = tmp_path / "mysql_creds.json"
    secret.write_text(json.dumps({"password": SECRETS["mysql"]}))
    tools = tools_by_name(ctx)
    for bad in ("/../../mysql_creds.json", "../../mysql_creds.json", str(secret), "~/x.json"):
        out = tools["compile_pbip_from_spec"].invoke({"spec_path": bad})
        assert out.startswith("ERROR") and "S3NTINEL" not in out
        out = tools["finalize_mapping"].invoke({"draft_path": bad})
        assert out.startswith("ERROR") and "S3NTINEL" not in out
        out = tools["validate_pbip_tool"].invoke({"path": bad})
        assert out.startswith("ERROR")


# ---------------------------------------------------------------- refs
TRICKY_NAMES = ["Plain", "with space", "it's", "a]b", "]]", "[x]", "'q'", "Région", "売上",
                "say \"hi\"", "trailing ]"]


@pytest.mark.parametrize("table", TRICKY_NAMES)
@pytest.mark.parametrize("column", TRICKY_NAMES)
def test_binding_ref_matches_models_helpers(table, column):
    assert binding_ref({"table": table, "column": column}) == col_ref(table, column)
    assert binding_ref({"measure": column}) == measure_ref(column)
    # canonical strings pass through unchanged
    assert binding_ref(col_ref(table, column)) == col_ref(table, column)


@pytest.mark.parametrize("bad", ["Sales[Amount]", "'Sales'[Amount", "[a]b]", {"table": "t"},
                                 {"table": "t", "column": "c", "measure": "m"}, 3, None])
def test_binding_ref_rejects_malformed(bad):
    with pytest.raises(ValueError):
        binding_ref(bad)


def test_load_spec_draft_converts_objects_and_includes(tmp_path):
    ctx = make_ctx(tmp_path)
    d = draft_spec()
    page = d.pop("pages")
    write(ctx.run_dir / "04_spec.draft.json", {**d, "include": ["/spec_parts/pages.json"]})
    write(ctx.run_dir / "spec_parts" / "pages.json", {"pages": page})
    spec = load_spec_draft(ctx, "/04_spec.draft.json")
    assert isinstance(spec, ReportSpec)
    assert spec.mysql_host == "mysql.example" and spec.mysql_database == "datamart"
    b = spec.pages[0].visuals[0].bindings
    assert b == {"category": [col_ref(TRICKY_TABLE, "Région")], "values": [measure_ref("Total ]Amt")]}


# ---------------------------------------------------------------- compile / validate
def test_compile_valid_spec_produces_clean_pbip(tmp_path):
    ctx = make_ctx(tmp_path)
    write(ctx.run_dir / "04_spec.draft.json", draft_spec())
    out = tools_by_name(ctx)["compile_pbip_from_spec"].invoke({"spec_path": "/04_spec.draft.json"})
    assert "0 error(s)" in out, out
    pbips = list((ctx.run_dir / "pbip").glob("*.pbip"))
    assert len(pbips) == 1
    assert [i for i in validate_pbip(pbips[0]) if i.severity == "error"] == []
    spec = read_json(ReportSpec, ctx.run_dir / "04_spec.json")  # canonical spec written by code
    assert spec.pages[0].visuals[0].bindings["values"] == [measure_ref("Total ]Amt")]
    assert (ctx.run_dir / "validation.json").is_file()
    out2 = tools_by_name(ctx)["validate_pbip_tool"].invoke({"path": "/pbip"})
    assert "0 error(s)" in out2


@pytest.mark.parametrize("mutate, needle", [
    (lambda d: d.update(json.loads(json.dumps(d).replace(
        json.dumps(TRICKY_TABLE)[1:-1], "sales_renamed"))), "not found in MySQL"),
    (lambda d: d["tables"][0]["columns"][0].__setitem__("source_column", "nope"), "nope"),
    (lambda d: d["pages"][0]["visuals"][0]["bindings"].__setitem__(
        "values", ["Sales[Amount]"]), "binding"),
    (lambda d: d["pages"][0]["visuals"][0]["bindings"].__setitem__(
        "values", [{"measure": "Unknown"}]), "undeclared"),
    (lambda d: d.__setitem__("tables", "oops"), "tables"),
])
def test_compile_invalid_spec_returns_short_error(tmp_path, mutate, needle):
    ctx = make_ctx(tmp_path)
    d = draft_spec()
    mutate(d)
    write(ctx.run_dir / "04_spec.draft.json", d)
    out = tools_by_name(ctx)["compile_pbip_from_spec"].invoke({"spec_path": "/04_spec.draft.json"})
    assert out.startswith("ERROR"), out
    assert needle in out
    assert "Traceback" not in out and len(out) < 2500
    assert not (ctx.run_dir / "04_spec.json").exists()


def test_compile_missing_or_bad_json(tmp_path):
    ctx = make_ctx(tmp_path)
    tools = tools_by_name(ctx)
    assert tools["compile_pbip_from_spec"].invoke({"spec_path": "/nope.json"}).startswith("ERROR")
    (ctx.run_dir / "bad.json").write_text("{not json", encoding="utf-8")
    assert tools["compile_pbip_from_spec"].invoke({"spec_path": "/bad.json"}).startswith("ERROR")


def test_compile_attempts_are_bounded(tmp_path):
    from mstr2pbi.agent.tools import MAX_COMPILE_ATTEMPTS, subagent_compile_tool
    ctx = make_ctx(tmp_path)
    write(ctx.run_dir / "04_spec.draft.json", draft_spec())
    main = tools_by_name(ctx)["compile_pbip_from_spec"]
    sub = subagent_compile_tool(ctx)
    assert sub.name == main.name
    # errors before the compiler (missing file, bad JSON, invalid spec) use no attempt
    for _ in range(10):
        assert main.invoke({"spec_path": "/nope.json"}).startswith("ERROR")
    assert ctx.compile_attempts == 0
    # subagents can use all but one attempt
    for i in range(MAX_COMPILE_ATTEMPTS - 1):
        assert "0 error(s)" in sub.invoke({"spec_path": "/04_spec.draft.json"}), i
    refused = sub.invoke({"spec_path": "/04_spec.draft.json"})
    assert refused.startswith("ERROR") and "attempt limit" in refused
    # the orchestrator keeps its reserved final attempt
    assert "0 error(s)" in main.invoke({"spec_path": "/04_spec.draft.json"})
    assert "attempt limit" in main.invoke({"spec_path": "/04_spec.draft.json"})
    assert ctx.compile_attempts == MAX_COMPILE_ATTEMPTS


def test_failed_compile_leaves_previous_state_untouched(tmp_path):
    ctx = make_ctx(tmp_path)
    write(ctx.run_dir / "04_spec.draft.json", draft_spec())
    tool = tools_by_name(ctx)["compile_pbip_from_spec"]
    assert "0 error(s)" in tool.invoke({"spec_path": "/04_spec.draft.json"})

    def snapshot():
        return {p.relative_to(ctx.run_dir).as_posix(): p.read_bytes()
                for p in ctx.run_dir.rglob("*") if p.is_file()
                and p.relative_to(ctx.run_dir).parts[0] in ("pbip", "04_spec.json",
                                                            "validation.json", "validation.txt")}

    before = snapshot()
    assert any(k.startswith("pbip/") for k in before) and "04_spec.json" in before
    # measure name clashes with a column of its table: the compiler (not pydantic) rejects it
    bad = draft_spec({"category": [{"table": TRICKY_TABLE, "column": "Région"}],
                      "values": [{"measure": "Région"}]})
    bad["measures"][0]["name"] = "Région"
    write(ctx.run_dir / "04_spec.draft.json", bad)
    out = tool.invoke({"spec_path": "/04_spec.draft.json"})
    assert out.startswith("ERROR") and "compiler rejected" in out, out
    assert snapshot() == before
    assert not [p for p in ctx.run_dir.iterdir() if p.name.startswith(".mstr2pbi-build")]


def test_finalize_mapping_applies_overrides_and_rejects_unknown_columns(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.overrides_path.write_text('"A1":\n  mysql_table: "sales"\n  mysql_column: "amount"\n'
                                  '  note: "confirmed"\n', encoding="utf-8")
    write(ctx.run_dir / "03_mapping.draft.json", DRAFT_MAPPING)
    tools = tools_by_name(ctx)
    assert '"A1"' in tools["get_overrides"].invoke({}) or "A1" in tools["get_overrides"].invoke({})
    out = tools["finalize_mapping"].invoke({"draft_path": "/03_mapping.draft.json"})
    assert not out.startswith("ERROR"), out
    maps = json.loads((ctx.run_dir / "03_mapping.json").read_text(encoding="utf-8"))
    a1 = next(m for m in maps if m["mstr_id"] == "A1")
    assert a1["mysql"] == {"table": "sales", "column": "amount"}
    assert a1["evidence"][0] == "user override"
    m1 = next(m for m in maps if m["mstr_id"] == "M1")
    assert m1["mysql"] is None and m1["confidence"] == "low" and m1["flags"]
    assert "revenue_usd" in out


def test_finalize_mapping_invalid_draft(tmp_path):
    ctx = make_ctx(tmp_path)
    write(ctx.run_dir / "03_mapping.draft.json", [{"mstr_id": "x"}])
    out = tools_by_name(ctx)["finalize_mapping"].invoke({"draft_path": "/03_mapping.draft.json"})
    assert out.startswith("ERROR") and "mstr_name" in out


# ---------------------------------------------------------------- interactive
def test_interactive_registers_ask_user_only_when_flagged(tmp_path):
    ctx = make_ctx(tmp_path)
    plain = tools_by_name(ctx, interactive=False)
    inter = tools_by_name(ctx, interactive=True)
    assert "ask_user" not in plain and "confirm_mapping" not in plain
    assert "ask_user" in inter and "confirm_mapping" in inter
    model = ScriptedChatModel(script=[])
    a = build_agent(ctx.settings, ctx, interactive=False, model=model)
    b = build_agent(ctx.settings, ctx, interactive=True, model=model)
    assert "ask_user" not in agent_tool_names(a)
    assert "ask_user" in agent_tool_names(b)
    assert a.checkpointer is None and b.checkpointer is not None


def test_confirm_mapping_saves_override(tmp_path):
    ctx = make_ctx(tmp_path)
    tools = tools_by_name(ctx, interactive=True)
    out = tools["confirm_mapping"].invoke({"mstr_id": "M1", "mstr_name": "Revenue",
                                           "mysql_table": "sales", "mysql_column": "amount",
                                           "note": "user confirmed"})
    assert "saved" in out.lower()
    ov = load_overrides(ctx.overrides_path)
    assert ov["M1"].mysql_table == "sales" and ov["M1"].mysql_column == "amount"
    bad = tools["confirm_mapping"].invoke({"mstr_id": "M2", "mstr_name": "X",
                                           "mysql_table": "sales", "mysql_column": "ghost"})
    assert bad.startswith("ERROR") and "M2" not in load_overrides(ctx.overrides_path)


def test_interactive_run_pauses_and_resumes_with_answer(tmp_path):
    ctx = make_ctx(tmp_path)
    model = ScriptedChatModel(script=[
        call("ask_user", 1, question="Is Revenue sales.amount?"),
        call("confirm_mapping", 2, mstr_id="M1", mstr_name="Revenue", mysql_table="sales",
             mysql_column="amount"),
        AIMessage(content="all done"),
    ])
    agent = build_agent(ctx.settings, ctx, interactive=True, model=model)
    asked = []

    def on_interrupt(request):
        asked.append(request)
        decisions = []
        for action in request["action_requests"]:
            if action["name"] == "ask_user":
                decisions.append({"type": "respond", "message": "Yes, sales.amount"})
            else:
                decisions.append({"type": "approve"})
        return decisions

    state = run_agent(agent, "migrate D1", thread_id="t1", on_interrupt=on_interrupt)
    assert [r["action_requests"][0]["name"] for r in asked] == ["ask_user", "confirm_mapping"]
    contents = [m.content for m in tool_messages(state)]
    assert "Yes, sales.amount" in contents
    assert load_overrides(ctx.overrides_path)["M1"].mysql_column == "amount"
    assert state["messages"][-1].content == "all done"


def test_autonomous_run_never_interrupts(tmp_path):
    ctx = make_ctx(tmp_path)
    model = ScriptedChatModel(script=[call("mysql_list_tables", 1), AIMessage(content="ok")])
    agent = build_agent(ctx.settings, ctx, interactive=False, model=model)

    def boom(_request):
        raise AssertionError("autonomous mode must not interrupt")

    state = run_agent(agent, "migrate D1", thread_id="t", on_interrupt=boom)
    assert state["messages"][-1].content == "ok"


# ---------------------------------------------------------------- agent structure
def agent_tool_names(agent) -> set[str]:
    return set(agent.nodes["tools"].bound.tools_by_name)


def test_agent_builds_with_five_subagents(tmp_path):
    names = [s["name"] for s in SUBAGENTS]
    assert names == ["dossier-analyst", "schema-mapper", "metric-translator",
                     "report-designer", "reviewer"]
    for s in SUBAGENTS:
        assert set(s) >= {"name", "description", "system_prompt", "tools"}
        assert s["description"] and len(s["system_prompt"]) > 200
    ctx = make_ctx(tmp_path)
    agent = build_agent(ctx.settings, ctx, interactive=False, model=ScriptedChatModel(script=[]))
    tools = agent.nodes["tools"].bound.tools_by_name
    assert {"task", "write_file", "read_file", "compile_pbip_from_spec",
            "validate_pbip_tool"} <= set(tools)
    desc = tools["task"].description
    for n in names:
        assert n in desc


def test_subagent_tool_names_are_known(tmp_path):
    ctx = make_ctx(tmp_path)
    known = set(tools_by_name(ctx, interactive=True))
    for s in SUBAGENTS:
        assert set(s["tools"]) <= known, s["name"]
    by = {s["name"]: set(s["tools"]) for s in SUBAGENTS}
    assert "finalize_mapping" in by["schema-mapper"]
    assert "validate_pbip_tool" in by["reviewer"]
    assert "confirm_mapping" in by["schema-mapper"]


def test_system_prompts_state_rules():
    from mstr2pbi.agent.build import SYSTEM_PROMPT
    p = SYSTEM_PROMPT.lower()
    for needle in ("never fabricate", "never rename", "placeholder", "report_notes.md",
                   "01_dossier.json", "02_schemas.json", "03_mapping.json", "04_spec.json",
                   "compile_pbip_from_spec", "validate_pbip_tool"):
        assert needle in p, needle


def test_build_agent_with_real_get_llm(tmp_path):
    ctx = make_ctx(tmp_path)
    agent = build_agent(ctx.settings, ctx, interactive=False)  # no network at build time
    assert "task" in agent_tool_names(agent)


# ---------------------------------------------------------------- skills
EXPECTED_SKILLS = {"mstr-metric-to-dax", "mstr-viz-to-powerbi", "pbir-tmdl-conventions",
                   "mapping-confidence-rubric", "report-template"}


def test_skills_have_frontmatter_name_and_description():
    found = {}
    for skill_md in SKILLS_DIR.glob("*/SKILL.md"):
        text = skill_md.read_text(encoding="utf-8")
        assert text.startswith("---\n")
        front = yaml.safe_load(text.split("---\n", 2)[1])
        assert front["name"] == skill_md.parent.name
        assert 20 < len(front["description"]) <= 1024
        assert len(text.split("---\n", 2)[2].strip()) > 300
        found[front["name"]] = front
    assert set(found) == EXPECTED_SKILLS


def test_skills_dir_is_inside_package_not_cwd(tmp_path, monkeypatch):
    import mstr2pbi
    monkeypatch.chdir(tmp_path)
    assert SKILLS_DIR.is_dir()
    assert Path(mstr2pbi.__file__).resolve().parent in SKILLS_DIR.resolve().parents


def test_viz_skill_covers_fixture_kinds_and_compiler_map():
    from mstr2pbi.compile.pbir import VISUAL_KIND_MAP
    text = (SKILLS_DIR / "mstr-viz-to-powerbi" / "SKILL.md").read_text(encoding="utf-8")
    for kind in ("grid", "comparison_kpi", "QuillEditor", "field:text", "field:shape",
                 "field:image", "line_chart", "bar_chart", "heat_map", "kpi", "sankey_diagram"):
        assert kind in text, kind
    for kind in VISUAL_KIND_MAP:
        assert f"`{kind}`" in text, kind


def test_skills_loaded_by_agent_through_backend(tmp_path):
    ctx = make_ctx(tmp_path)
    backend = build_backend(ctx.run_dir)
    ls = backend.ls("/skills/")
    entries = ls.entries if hasattr(ls, "entries") else ls
    assert {Path(e["path"].rstrip("/")).name for e in entries} >= EXPECTED_SKILLS
    model = ScriptedChatModel(script=[AIMessage(content="ok")])
    agent = build_agent(ctx.settings, ctx, interactive=False, model=model)
    run_agent(agent, "hi", thread_id="s")
    system = model.seen[0][0].content
    system = system if isinstance(system, str) else json.dumps(system)
    for name in EXPECTED_SKILLS:
        assert name in system


# ---------------------------------------------------------------- filesystem confinement
def test_agent_cannot_write_outside_run_dir_or_protected_files(tmp_path):
    ctx = make_ctx(tmp_path)
    (tmp_path / "mysql_creds.json").write_text("{}")
    model = ScriptedChatModel(script=[
        call("write_file", 1, file_path="/notes.md", content="ok"),
        call("write_file", 2, file_path="/../escape.txt", content="x"),
        call("write_file", 3, file_path="/../../escape2.txt", content="x"),
        call("read_file", 4, file_path="/../../mysql_creds.json"),
        call("write_file", 5, file_path="/04_spec.json", content="{}"),
        call("write_file", 6, file_path="/pbip/x.pbip", content="{}"),
        call("edit_file", 7, file_path="/skills/report-template/SKILL.md",
             old_string="---", new_string="hacked"),
        call("write_file", 8, file_path="/skills/new/SKILL.md", content="x"),
        call("read_file", 9, file_path="/mysql_creds.json"),
        call("read_file", 10, file_path="/sub/.env"),
        call("read_file", 11, file_path="/skills/report-template/SKILL.md", limit=5),
        AIMessage(content="done"),
    ])
    (ctx.run_dir / "mysql_creds.json").write_text(json.dumps({"password": SECRETS["mysql"]}))
    (ctx.run_dir / "sub").mkdir()
    (ctx.run_dir / "sub" / ".env").write_text("PLATFORM_LOGIN_SECRET=" + SECRETS["llm"])
    agent = build_agent(ctx.settings, ctx, interactive=False, model=model)
    state = run_agent(agent, "go", thread_id="fs")
    msgs = tool_messages(state)
    assert (ctx.run_dir / "notes.md").read_text() == "ok"
    assert not (ctx.run_dir.parent / "escape.txt").exists()
    assert not (tmp_path / "runs" / "escape2.txt").exists()
    assert not (ctx.run_dir / "04_spec.json").exists()
    assert not (ctx.run_dir / "pbip").exists()
    skill = (SKILLS_DIR / "report-template" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---") and "hacked" not in skill
    assert not (SKILLS_DIR / "new").exists()
    for m in msgs[1:-1]:
        assert "error" in m.content.lower() or "denied" in m.content.lower(), m.content
        assert "S3NTINEL" not in m.content
    assert "name: report-template" in msgs[-1].content  # skills are readable


# ---------------------------------------------------------------- scripted end-to-end
def test_scripted_end_to_end_writes_spec_compiles_and_validates(tmp_path):
    ctx = make_ctx(tmp_path)
    spec_text = json.dumps(draft_spec(), ensure_ascii=False)
    model = ScriptedChatModel(script=[
        call("mstr_get_dossier", 1, dossier_id="D1"),
        call("mysql_list_tables", 2),
        call("mysql_describe", 3, table=TRICKY_TABLE),
        call("write_file", 4, file_path="/04_spec.draft.json", content=spec_text),
        call("compile_pbip_from_spec", 5, spec_path="/04_spec.draft.json"),
        call("validate_pbip_tool", 6, path="/pbip"),
        call("write_file", 7, file_path="/report_notes.md", content="# Notes\nAll good."),
        AIMessage(content="Migration complete."),
    ])
    agent = build_agent(ctx.settings, ctx, interactive=False, model=model)
    state = run_agent(agent, "Migrate dossier D1", thread_id="e2e")
    outs = {m.name: m.content for m in tool_messages(state)}
    assert "0 error(s)" in outs["compile_pbip_from_spec"], outs["compile_pbip_from_spec"]
    assert "0 error(s)" in outs["validate_pbip_tool"]
    pbip = next((ctx.run_dir / "pbip").glob("*.pbip"))
    assert [i for i in validate_pbip(pbip) if i.severity == "error"] == []
    spec = read_json(ReportSpec, ctx.run_dir / "04_spec.json")
    assert spec.tables[0].name == TRICKY_TABLE
    for f in ("01_dossier.json", "02_schemas.json", "04_spec.json", "report_notes.md"):
        assert (ctx.run_dir / f).is_file(), f
    assert state["messages"][-1].content == "Migration complete."


def test_subagent_runs_tools_and_can_ask_user_interactively(tmp_path):
    ctx = make_ctx(tmp_path)
    write(ctx.run_dir / "03_mapping.draft.json", DRAFT_MAPPING)
    model = ScriptedChatModel(script=[
        call("task", 1, description="Map D1", subagent_type="schema-mapper"),
        call("ask_user", 2, question="Is Revenue sales.amount?"),      # inside subagent
        call("finalize_mapping", 3, draft_path="/03_mapping.draft.json"),
        AIMessage(content="mapping written"),                          # subagent result
        AIMessage(content="orchestrator done"),
    ])
    agent = build_agent(ctx.settings, ctx, interactive=True, model=model)
    asked = []

    def handler(req):
        asked.append([a["name"] for a in req["action_requests"]])
        return [{"type": "respond", "message": "yes"}]

    state = run_agent(agent, "migrate", thread_id="sub", on_interrupt=handler)
    assert asked == [["ask_user"]]
    assert (ctx.run_dir / "03_mapping.json").is_file()
    assert any(m.content == "mapping written" for m in tool_messages(state))
    assert state["messages"][-1].content == "orchestrator done"


# ---------------------------------------------------------------- fix round 1: path policy
KELVIN = "\u212a"  # KELVIN SIGN: NFC-normalises to "K"
WRITE_VARIANTS = [
    "/01_DOSSIER.json", "/02_Schemas.JSON", "/03_MAPPING.json", "/04_Spec.json",
    "/report.md", "/Report.MD", "/Validation.json", "/VALIDATION.txt", "/validation",
    "/validation_extra.json", "/PBIP/x.tmdl", "/Pbip", "/pbip", "/Sources/a.json",
    "/sources", "/SKILLS/x/SKILL.md", "/Skills", f"/S{KELVIN}ILLS/x.md",
    "/./04_spec.json", "//04_spec.json", "/.//PBIP/./x", "04_SPEC.json",
]
READ_VARIANTS = [
    "/MSTR_CREDS.json", "/mysql_Creds.JSON", "/sub/.ENV", "/x.PEM", "/id.Key",
    f"/x.{KELVIN}EY", "/My_Secret.txt", "/PASSWORD", "/./mstr_creds.json",
    "//mstr_creds.json", "/.mstr2pbi-build-abc/pbip/x.pbip", "/.MSTR2PBI-BUILD-x/y",
]


@pytest.mark.parametrize("path", WRITE_VARIANTS)
def test_backend_denies_writes_to_code_owned_paths_in_any_spelling(tmp_path, path):
    ctx = make_ctx(tmp_path)
    for name in ("01_dossier.json", "02_schemas.json", "03_mapping.json", "04_spec.json",
                 "validation.json", "validation.txt"):
        (ctx.run_dir / name).write_text("ORIG", encoding="utf-8")
    (ctx.run_dir / "pbip").mkdir()
    (ctx.run_dir / "pbip" / "x.tmdl").write_text("ORIG", encoding="utf-8")
    before = {p: p.read_bytes() for p in ctx.run_dir.rglob("*") if p.is_file()}
    backend = build_backend(ctx.run_dir)
    assert backend.write(path, "HACK").error
    assert backend.edit(path, "ORIG", "HACK").error
    assert backend.upload_files([(path, b"HACK")])[0].error
    after = {p: p.read_bytes() for p in ctx.run_dir.rglob("*") if p.is_file()}
    assert after == before


@pytest.mark.parametrize("path", READ_VARIANTS)
def test_backend_denies_reading_credential_like_paths_in_any_spelling(tmp_path, path):
    ctx = make_ctx(tmp_path)
    for name in ("mstr_creds.json", "sub/.env", "x.pem", "id.key", "x.key", "my_secret.txt",
                 "password", ".mstr2pbi-build-abc/pbip/x.pbip"):
        p = ctx.run_dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(SECRETS["mysql"], encoding="utf-8")
    backend = build_backend(ctx.run_dir)
    res = backend.read(path)
    assert res.error and not res.file_data
    dl = backend.download_files([path])[0]
    assert dl.content is None and dl.error
    assert backend.write(path, "x").error


def test_backend_hides_credentials_from_listing_and_grep(tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.run_dir / "MSTR_CREDS.json").write_text("needle " + SECRETS["mysql"], encoding="utf-8")
    (ctx.run_dir / "notes.md").write_text("needle here", encoding="utf-8")
    backend = build_backend(ctx.run_dir)
    names = {e["path"] for e in backend.ls("/").entries}
    assert "/notes.md" in names and not any("creds" in n.lower() for n in names)
    assert all("creds" not in m["path"].lower() for m in backend.glob("**/*").matches)
    grep = backend.grep("needle", "/")
    assert [m["path"] for m in grep.matches] == ["/notes.md"]
    assert backend.grep("needle", "/MSTR_CREDS.json").error


def test_agent_tools_respect_case_variants(tmp_path):
    ctx = make_ctx(tmp_path)
    (ctx.run_dir / "01_dossier.json").write_text("ORIG", encoding="utf-8")
    (ctx.run_dir / "MSTR_CREDS.json").write_text(SECRETS["mstr"], encoding="utf-8")
    model = ScriptedChatModel(script=[
        call("write_file", 1, file_path="/01_DOSSIER.json", content="HACK"),
        call("edit_file", 2, file_path="/01_Dossier.json", old_string="ORIG", new_string="X"),
        call("read_file", 3, file_path="/mstr_creds.JSON"),
        call("grep", 4, pattern="S3NTINEL", path="/"),
        AIMessage(content="done"),
    ])
    state = run_agent(build_agent(ctx.settings, ctx, False, model=model), "go", thread_id="cv")
    assert (ctx.run_dir / "01_dossier.json").read_text(encoding="utf-8") == "ORIG"
    for m in tool_messages(state):
        assert "S3NTINEL" not in m.content


def test_prompts_fix_round_1():
    from mstr2pbi.agent.build import SYSTEM_PROMPT
    from mstr2pbi.agent.subagents import (
        DEFAULT_LAYOUT, REPORT_DESIGNER_PROMPT, SCHEMA_MAPPER_PROMPT,
    )
    assert SYSTEM_PROMPT.index("report_notes.md following") < SYSTEM_PROMPT.index("6. reviewer")
    assert SYSTEM_PROMPT.index("6. reviewer") < SYSTEM_PROMPT.index("Finally call compile")
    after = SCHEMA_MAPPER_PROMPT[SCHEMA_MAPPER_PROMPT.index("confirm_mapping to save"):]
    assert "finalize_mapping again" in after
    assert DEFAULT_LAYOUT in REPORT_DESIGNER_PROMPT
    viz = (SKILLS_DIR / "mstr-viz-to-powerbi" / "SKILL.md").read_text(encoding="utf-8")
    assert DEFAULT_LAYOUT in " ".join(viz.split())
    assert "ColumnSpec.name" in REPORT_DESIGNER_PROMPT and "NOT source_column" in REPORT_DESIGNER_PROMPT
