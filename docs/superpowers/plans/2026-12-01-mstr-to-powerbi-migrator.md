# MSTR → Power BI Dossier Migrator Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Python CLI that migrates one MicroStrategy dossier to a Power BI Project (PBIP) folder plus REPORT.md, using a Deep Agents agent backed by the in-house LLM.

**Architecture:** Deterministic source tools (MSTR REST, Snowflake, MySQL) feed a Deep Agents orchestrator with five subagents and skills. The agent produces a Pydantic-validated `ReportSpec`; deterministic compilers turn it into TMDL + PBIR files; a validator and a report renderer finish the run. Stages exchange JSON artifacts in `runs/<dossier>/`.

**Tech Stack:** Python ≥3.11, uv, Typer, Pydantic v2, `deepagents`, `langchain-openai`, `requests`, `snowflake-connector-python`, `pymysql`, `jsonschema`, PyYAML, pytest, `responses`.

**Spec:** `docs/superpowers/specs/2026-12-01-mstr-to-powerbi-migrator-design.md`

## Global Constraints

- One dossier per run; input is a dossier ID or name. Output is a PBIP folder; no Power BI Service/Fabric calls.
- MSTR version 11.3.1260.01867; dev project ID `2B56FACA0046FBDB54EBEDA9229C93DD`; sample dossiers `B94CD5C0834E941FC3C4A9A9E1344716`, `C972814A71470DB22993DBB3DDDC514F`.
- LLM: OpenAI-compatible service via `langchain_openai.ChatOpenAI`; model `anthropic.claude-sonnet-4-6`; `temperature=0`, `max_completion_tokens=8096`; headers `X-Digitalai-Account-ID`, `X-Digitalai-AppName`; realm default `digitalai`; scopes `openid dai-svc`; token endpoint from `{platform_url}/identity/accounts/{realm}/.well-known/openid-configuration/`.
- Credentials come from `mstr_creds.json`, `snowflake_creds.json`, `mysql_creds.json` (location is a setting) and env/`.env`. Never printed, logged, written to run folders, REPORT.md or fixtures. All three files and `runs/` are git-ignored.
- All source access is read-only. Column profiles (aggregates) are on by default; raw sample rows are off by default with a row limit setting.
- Python writes all TMDL/PBIR; the LLM never writes those files. Unmappable items become a placeholder plus a flag; never invent a MySQL column.
- Autonomous by default; `--interactive` pauses on low-confidence mappings/untranslatable metrics; confirmed answers are saved to the YAML overrides file.
- Target Power BI Desktop 2.159.1231.0 (x64); Import mode; MySQL M connector `MySQL.Database(host, database)`; host/database in the PBIP, never user/password.
- v1 acceptance: PBIP opens in Desktop without errors; every visual/measure binds to an existing datamart column or an explicit placeholder; REPORT.md lists all flags and a manual-verification checklist.

## Review Focus

1. MySQL table/column names with spaces, quotes, reserved words or non-ASCII characters must be correctly quoted in TMDL and M (tested in Task 6).
2. A dossier with zero pages, an empty page, or a visual with no fields must still produce an openable PBIP and a flagged report (Task 7).
3. A dossier name that matches several MSTR dossiers must stop with a list of candidates, not pick one (Task 4).
4. Secrets (client secret, DB passwords, bearer token) must never appear in any file under the run folder or in logs (Task 12).
5. Bearer token expiry or a 429/5xx mid-run must refresh/retry, not abort a long agent run (Task 2).

## File Structure

```
pyproject.toml  .gitignore  config.example.yaml
src/mstr2pbi/
  config.py            Settings loading (yaml + creds json + env)
  models.py            Dossier, Mapping, ReportSpec Pydantic models
  llm/auth.py          get_bearer_token(); TokenProvider with refresh
  llm/client.py        get_llm(settings); preflight(llm)
  sources/mstr.py      MstrClient (REST) + normalize_dossier()
  sources/snowflake.py SnowflakeMetadata (tables, views, DDL, profile)
  sources/mysql.py     MysqlMetadata (tables, columns, profile)
  anonymize.py         fixture anonymiser
  overrides.py         YAML overrides load/save
  compile/tmdl.py      ReportSpec -> TMDL files
  compile/pbir.py      ReportSpec -> PBIR files
  compile/pbip.py      assemble .pbip folder (calls tmdl + pbir)
  validate.py          validate_pbip(path) -> list[Issue]
  agent/tools.py       LangChain tools wrapping sources/compile/validate
  agent/subagents.py   five subagent definitions
  agent/build.py       build_agent(settings, interactive)
  agent/skills/<name>/SKILL.md
  report.py            render_report(run_dir) -> REPORT.md
  cli.py               Typer app: preflight, migrate
tests/ (mirrors src) + tests/fixtures/
docs/mstr-api-findings.md   output of the Task 4 spike
```

---

### Task 1: Scaffold and settings loader

**Files:** Create `pyproject.toml`, `.gitignore`, `config.example.yaml`, `src/mstr2pbi/__init__.py`, `src/mstr2pbi/config.py`; Test `tests/test_config.py`.

**Interfaces:**
- Produces: `class Settings(BaseModel)` with nested `mstr`, `snowflake`, `mysql`, `llm` sections (llm fields: `platform_url, realm="digitalai", scopes=("openid","dai-svc"), llm_service_url, account_id, app_name, model_name="anthropic.claude-sonnet-4-6", temperature=0, max_completion_tokens=8096, timeout_seconds, max_retries`; secrets typed `SecretStr`), plus `sampling: {profiles: bool=True, sample_rows: int=0}`; `def load_settings(config_path: Path, creds_dir: Path | None = None) -> Settings`; `Settings.safe_dump() -> dict` with every `SecretStr` replaced by `"***"`.

- [ ] **Step 1: Write failing tests** — `test_load_settings_reads_creds_files` (tmp `*_creds.json` + yaml; assert `settings.mysql.host`), `test_env_overrides_secret` (env `PLATFORM_LOGIN_SECRET` wins), `test_safe_dump_masks_secrets` (`"hunter2" not in json.dumps(s.safe_dump())`), `test_missing_creds_file_error_names_file_not_contents`.
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -v` → FAIL (module missing).
- [ ] **Step 3: Implement** scaffold (deps in Tech Stack, `uv` project, `.gitignore` for `*_creds.json`, `.env`, `runs/`, `.venv/`) and `config.py`. Creds JSON key names are discovered from the user's real files by listing keys only (never values); document the mapping in `config.example.yaml`.
- [ ] **Step 4: Run** the tests → PASS.
- [ ] **Step 5: Commit** `feat: project scaffold and settings loader`.

### Task 2: LLM auth, client, token refresh, preflight

**Files:** Create `llm/auth.py`, `llm/client.py`; Test `tests/test_llm.py`.

**Interfaces:**
- Consumes: `Settings.llm`.
- Produces: `get_bearer_token(realm, client_id, client_secret, platform_url, scopes, timeout) -> tuple[str, float]` (token, expires_at epoch; raises `AuthTokenError`/`OpenIDConfigError`); `class TokenProvider: def __init__(self, settings: LlmSettings); def token(self) -> str` (re-fetches when within 60 s of expiry); `get_llm(settings: Settings) -> ChatOpenAI` (headers, temperature, max tokens as in Global Constraints; api key refreshes via `TokenProvider`); `preflight(llm) -> None` (token + one tool-calling request; raises `PreflightError` with a clear message).

- [ ] **Step 1: Write failing tests** using `responses`: `test_token_flow_posts_client_credentials` (asserts discovery URL, POST body `grant_type=client_credentials`, `scope="openid dai-svc"`), `test_token_provider_refreshes_near_expiry` (second call after fake clock advance triggers a second POST), `test_get_llm_sets_headers_and_model` (headers and `model == "anthropic.claude-sonnet-4-6"`), `test_retry_on_429_then_success`, `test_preflight_fails_clearly_when_model_does_not_call_tool`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** per the reference pattern in `k6i-predictive-analytics-service` `utils/auth.py` / `utils/llm.py`; refresh by passing a callable api key if the installed `langchain-openai` supports it, otherwise a thin `ChatOpenAI` subclass/wrapper that swaps the key before each call. Retry transient 5xx/429 with exponential backoff (`max_retries`).
- [ ] **Step 4: Run** → PASS. Then run once live: `uv run python -m mstr2pbi.cli preflight` is added in Task 12; for now run a REPL snippet and confirm a tool call round-trips.
- [ ] **Step 5: Commit** `feat: in-house LLM client with token refresh and preflight`.

### Task 3: Domain models

**Files:** Create `models.py`; Test `tests/test_models.py`.

**Interfaces:**
- Produces (all Pydantic v2): `Dossier(id, name, pages: list[Page], datasets: list[DatasetRef], filters: list[FilterDef], prompts: list[PromptDef])`; `Page(key, name, visuals: list[Visual], filters)`; `Visual(key, name, mstr_type, rows: list[FieldRef], columns: list[FieldRef], metrics: list[FieldRef], position: Box | None, raw: dict)`; `FieldRef(mstr_id, name, kind: Literal["attribute","metric","derived_metric"], formula: str | None, form: str | None)`; `Confidence = Literal["high","medium","low"]`; `Mapping(mstr_id, mstr_name, snowflake: ColumnRef | None, mysql: ColumnRef | None, confidence, evidence: list[str], flags: list[str])`; `ReportSpec(name, mysql_host, mysql_database, tables: list[TableSpec(name, role: Literal["fact","dimension","flat"], columns: list[ColumnSpec(name, data_type, source_column)])], relationships: list[RelationshipSpec], measures: list[MeasureSpec(name, table, dax, source_mstr_id, flagged: bool)], pages: list[PageSpec], flags: list[str])`; `VisualSpec(key, kind, title, bindings: dict[str, list[str]], position: Box, placeholder: bool)`; helper `write_json(model, path)` / `read_json(cls, path)`.

- [ ] **Step 1: Write failing tests**: `test_reportspec_roundtrip_json`, `test_mapping_requires_evidence_when_not_flagged_low` (a mapping with a MySQL target and empty evidence raises `ValidationError`), `test_spec_rejects_measure_on_unknown_table`, `test_visual_binding_must_reference_declared_column_or_measure` (unless `placeholder=True`).
- [ ] **Step 2–4:** run → implement → run (PASS).
- [ ] **Step 5: Commit** `feat: domain models and spec validation`.

### Task 4: MSTR client, normalizer, fixture anonymiser, and API spike

**Files:** Create `sources/mstr.py`, `anonymize.py`, `docs/mstr-api-findings.md`, `tests/fixtures/mstr/*.json`; Test `tests/test_mstr.py`, `tests/test_anonymize.py`.

**Interfaces:**
- Consumes: `Settings.mstr`, `models.Dossier`.
- Produces: `class MstrClient: def __init__(self, settings: MstrSettings, session: requests.Session | None = None); def login(self) -> None; def find_dossier(self, id_or_name: str) -> str` (returns ID; raises `AmbiguousDossierError(candidates: list[tuple[str,str]])` when a name matches several, `DossierNotFoundError`); `def get_dossier_definition(self, dossier_id: str) -> dict`; `get_object(self, type: str, id: str) -> dict`; `get_lineage(self, dossier_id: str) -> dict` (physical tables/columns via SQL view or equivalent found in the spike)`; `def normalize_dossier(raw: dict) -> Dossier`; `def anonymize(obj: dict, seed: str) -> dict` (replaces display names and string values, keeps structure/types/IDs hashed).

- [ ] **Step 1 (spike, live, opt-in via `pytest -m live`):** with the dev project and the two sample dossiers, call the 11.3.1260 REST API and record, in `docs/mstr-api-findings.md`: which endpoints return pages/visualization types/layout/filters/selectors/metric formulas, how lineage to Snowflake views is obtained, auth mode. If anything essential cannot be retrieved, **stop and report to the user** before continuing (spec §9b first spike).
- [ ] **Step 2: Write failing tests**: `test_find_dossier_ambiguous_name_lists_candidates`, `test_find_dossier_by_id_skips_search`, `test_normalize_dossier_sample_fixture` (page count, visual types and field kinds equal the values in the saved fixture), `test_normalize_handles_dossier_with_no_pages`, `test_anonymize_keeps_structure_removes_names` (no original display name or sampled value remains; keys/types unchanged).
- [ ] **Step 3: Implement** using mocked HTTP (`responses`) and the fixtures saved in Step 1 (anonymised, committed).
- [ ] **Step 4: Run** offline tests → PASS.
- [ ] **Step 5: Commit** `feat: MSTR client, normalizer and anonymised fixtures`.

### Task 5: Snowflake and MySQL metadata

**Files:** Create `sources/snowflake.py`, `sources/mysql.py`; Test `tests/test_sources.py`.

**Interfaces:**
- Produces: `SnowflakeMetadata(settings, connection=None)` with `list_objects(schema) -> list[ObjectInfo(name, kind: "table"|"view")]`, `describe(name) -> list[ColumnInfo(name, data_type, nullable)]`, `view_ddl(name) -> str`, `profile(name, column) -> ColumnProfile(distinct, min, max, null_rate)`, `sample(name, limit) -> list[dict]` (returns `[]` when `sample_rows == 0`). `MysqlMetadata(settings, connection=None)` with `list_tables() -> list[str]`, `describe(table) -> list[ColumnInfo]`, `profile(table, column)`, `sample(table, limit)`. All queries are read-only (`SELECT`/`DESCRIBE`/`SHOW`/`GET_DDL`); identifiers are validated/quoted, never string-interpolated unchecked.

- [ ] **Step 1: Write failing tests** with fake connections: `test_view_ddl_uses_get_ddl`, `test_profile_returns_aggregates_only`, `test_sample_disabled_by_default_returns_empty`, `test_identifier_with_semicolon_rejected`, `test_mysql_describe_maps_types`.
- [ ] **Step 2–4:** run → implement → run (PASS). Then one live read-only smoke check of each source using the user's creds (list tables only); report counts to the user.
- [ ] **Step 5: Commit** `feat: Snowflake and MySQL read-only metadata sources`.

### Task 6: TMDL compiler

**Files:** Create `compile/tmdl.py`; Test `tests/test_tmdl.py`, `tests/golden/model/`.

**Interfaces:**
- Consumes: `ReportSpec`.
- Produces: `compile_semantic_model(spec: ReportSpec, out_dir: Path) -> list[Path]` writing `<out_dir>/definition/{database.tmdl, model.tmdl, relationships.tmdl, tables/<table>.tmdl}` and `definition.pbism`; `quote_tmdl_name(name: str) -> str` (single-quotes names with spaces/special chars, escapes embedded quotes); M partition expression per table: `MySQL.Database("<host>", "<database>")` navigating to the table, Import mode; no user/password anywhere.

- [ ] **Step 1: Write failing tests**: `test_quote_tmdl_name_cases` (`Order Date`→`'Order Date'`, `O'Brien`→`'O''Brien'`, `plain`→`plain`, non-ASCII `Région` kept), `test_table_file_contains_columns_measures_and_partition` (golden file), `test_relationship_emitted_only_for_declared_relationships`, `test_flat_table_role_has_no_relationships`, `test_no_credentials_in_output` (spec carrying a password-like string in a flag never lands in files), `test_flagged_measure_gets_description_annotation`.
- [ ] **Step 2–4:** run → implement (match TMDL syntax accepted by Desktop 2.159; check against Microsoft's TMDL docs) → run (PASS).
- [ ] **Step 5: Commit** `feat: TMDL semantic model compiler`.

### Task 7: PBIR compiler and PBIP assembly

**Files:** Create `compile/pbir.py`, `compile/pbip.py`; Test `tests/test_pbir.py`, `tests/test_pbip.py`.

**Interfaces:**
- Consumes: `ReportSpec`, `compile_semantic_model`.
- Produces: `compile_report(spec, out_dir: Path, model_dir_name: str) -> list[Path]` writing `<name>.Report/{definition.pbir, definition/{report.json, version.json, pages/pages.json, pages/<id>/page.json, pages/<id>/visuals/<id>/visual.json}}`; `VISUAL_KIND_MAP: dict[str,str]` from spec `kind` to Power BI visual type; `compile_pbip(spec: ReportSpec, out_dir: Path) -> Path` returns path to `<name>.pbip` and `definition.pbir` points to the sibling semantic model by relative path; placeholder visuals render as a text box visual stating the original MSTR visual type.

- [ ] **Step 1: Write failing tests**: `test_visual_json_binds_fields_from_spec`, `test_placeholder_visual_is_textbox_with_original_type`, `test_empty_dossier_produces_one_blank_page` (zero pages in spec → report with one empty page and a flag), `test_page_without_visuals_ok`, `test_pbip_references_report_and_model_relative`.
- [ ] **Step 2–4:** run → implement (PBIR schema versions: use those Desktop 2.159 supports; vendor Microsoft's published JSON schemas under `src/mstr2pbi/schemas/` for Task 8) → run (PASS).
- [ ] **Step 5: Manual gate:** build a PBIP from a hand-written minimal `ReportSpec` and have the user open it in Power BI Desktop; fix format problems before moving on.
- [ ] **Step 6: Commit** `feat: PBIR compiler and PBIP assembly`.

### Task 8: PBIP validator

**Files:** Create `validate.py`; Test `tests/test_validate.py`.

**Interfaces:**
- Produces: `Issue(severity: Literal["error","warning"], path: str, message: str)`; `validate_pbip(pbip_path: Path) -> list[Issue]` — validates each PBIR JSON against the vendored schemas, checks TMDL files parse (balanced structure, known keywords), checks every visual binding references an existing table/column/measure.

- [ ] **Step 1: Write failing tests**: `test_valid_pbip_has_no_errors` (output of Task 7), `test_bad_visual_json_reports_path`, `test_binding_to_missing_column_is_error`, `test_broken_tmdl_indentation_is_error`.
- [ ] **Step 2–4:** run → implement → run (PASS).
- [ ] **Step 5: Commit** `feat: PBIP validator`.

### Task 9: Overrides file

**Files:** Create `overrides.py`; Test `tests/test_overrides.py`.

**Interfaces:**
- Produces: `load_overrides(path: Path) -> dict[str, OverrideEntry]` (YAML keyed by MSTR object ID or name; entry: `mysql_table, mysql_column, note`); `apply_overrides(mappings: list[Mapping], overrides) -> list[Mapping]` (override wins, confidence `high`, evidence `"user override"`); `save_override(path, key, entry) -> None` (preserves existing entries/comments order).

- [ ] **Step 1: Write failing tests**: `test_override_wins_over_agent_guess`, `test_save_override_appends_without_losing_entries`, `test_missing_file_is_empty`.
- [ ] **Step 2–4:** run → implement → run (PASS). **Step 5: Commit** `feat: mapping overrides`.

### Task 10: Agent tools, skills and subagents

**Files:** Create `agent/tools.py`, `agent/subagents.py`, `agent/build.py`, `agent/skills/{mstr-metric-to-dax,mstr-viz-to-powerbi,pbir-tmdl-conventions,mapping-confidence-rubric,report-template}/SKILL.md`; Test `tests/test_agent.py`.

**Interfaces:**
- Consumes: sources, compilers, validator, overrides, `get_llm`.
- Produces: `build_tools(ctx: RunContext) -> list[BaseTool]` where `RunContext(settings, run_dir, mstr, snowflake, mysql, overrides_path)`; tools: `mstr_get_dossier`, `mstr_get_object`, `mstr_get_lineage`, `snowflake_describe`, `snowflake_view_ddl`, `mysql_list_tables`, `mysql_describe`, `mysql_profile`, `compile_pbip_from_spec(spec_path)`, `validate_pbip_tool(path)`, `ask_user(question)` (only registered when interactive). Tools write large results to run-dir files and return the path plus a short summary. `SUBAGENTS: list[dict]` with `name, description, system_prompt, tools` for `dossier-analyst`, `schema-mapper`, `metric-translator`, `report-designer`, `reviewer`. `build_agent(settings, ctx, interactive: bool)` returns `create_deep_agent(model=get_llm(settings), tools=..., system_prompt=..., subagents=SUBAGENTS, skills=[...], interrupt_on=...)` (confirm exact kwargs against the installed `deepagents` version). System prompt states the principle: LLM decides meaning, code writes files; never fabricate columns; flag instead.

- [ ] **Step 1: Write failing tests** (fake chat model with scripted tool calls): `test_tools_do_not_return_secrets`, `test_large_result_goes_to_file_and_returns_path`, `test_interactive_registers_ask_user_only_when_flagged`, `test_agent_builds_with_five_subagents`, `test_skills_have_frontmatter_name_and_description`.
- [ ] **Step 2–4:** run → implement (skills content: DAX translation patterns incl. level/derived metrics; MSTR→Power BI visual mapping table; confidence rubric `high` = lineage + name/type match, `medium` = name or profile match, `low` = judgement only) → run (PASS).
- [ ] **Step 5: Commit** `feat: agent tools, subagents and skills`.

### Task 11: REPORT.md renderer

**Files:** Create `report.py`; Test `tests/test_report.py`.

**Interfaces:**
- Produces: `render_report(run_dir: Path) -> Path` reading `01_dossier.json … 04_spec.json` and validator issues; writes `REPORT.md` with sections: Summary, Data gathered, Mappings (table with confidence + evidence), DAX translations, Assumptions, Unmapped/flagged items, Implementation details, Manual-verification checklist (Desktop open steps incl. MySQL Connector/NET and credential prompt). Agent-written narrative is merged from `report_notes.md` if present.

- [ ] **Step 1: Write failing tests**: `test_every_flag_appears_in_report`, `test_low_confidence_mappings_listed_under_needs_review`, `test_report_contains_checklist`, `test_report_never_contains_secret_values`.
- [ ] **Step 2–4:** run → implement → run (PASS). **Step 5: Commit** `feat: REPORT.md renderer`.

### Task 12: CLI and end-to-end

**Files:** Create `cli.py`; Test `tests/test_cli.py`, `tests/test_e2e_offline.py`.

**Interfaces:**
- Produces: Typer app `mstr2pbi` with `preflight` and `migrate DOSSIER [--interactive] [--out PATH] [--mode import|directquery] [--config PATH] [--overrides PATH] [--notes TEXT]`; `migrate` order: load settings → preflight → resolve dossier (ambiguous name prints candidates, exit code 2) → build agent → invoke → validate → render report → print run-folder path. `import` is the only fully supported mode; `directquery` is accepted and written to the spec but flagged in REPORT.md as untested.

- [ ] **Step 1: Write failing tests**: `test_migrate_ambiguous_name_exits_2_with_candidates`, `test_preflight_failure_exits_before_touching_sources`, `test_e2e_offline_fake_llm_produces_pbip_and_report` (fixtures + scripted fake model; asserts `.pbip` exists, `validate_pbip` has no errors, REPORT.md exists), `test_no_secret_in_run_folder_or_logs` (scan every file and captured log for the fake secret values).
- [ ] **Step 2–4:** run → implement → run (PASS).
- [ ] **Step 5: Live run:** `uv run mstr2pbi migrate B94CD5C0834E941FC3C4A9A9E1344716`, then `migrate C972814A71470DB22993DBB3DDDC514F --interactive`; hand both PBIP folders to the user to open in Desktop and report back; fix issues found.
- [ ] **Step 6: Commit** `feat: CLI and end-to-end flow`.

---

## Self-review notes

- Spec coverage: §5 pipeline → Tasks 3–12; §6 LLM → Task 2; §7 inputs → Tasks 1, 12; §9b (spike, acceptance bar, MySQL connector, sampling defaults, fixtures) → Tasks 4, 5, 6, 7, 11; synthetic fixtures for hard cases are built inside Task 4/7 tests (add selector/panel-stack/prompt/derived-metric fixtures in `tests/fixtures/synthetic/`).
- Open until built: exact MSTR endpoints (Task 4 spike), Deep Agents kwargs (Task 10), TMDL/PBIR schema versions (Tasks 6–8).
