# MSTR → Power BI Dossier Migrator — Design

Date: 2026-12-01. Status: draft for review.

## 1. Intent and why

Build a reusable Python CLI that migrates one MicroStrategy dossier at a time into an equivalent Power BI report, delivered as a Power BI Project (PBIP) folder that a person opens in Power BI Desktop and publishes manually.

Why: Digital.ai has MSTR dossiers built on Snowflake (dimensions/facts built by ETL) and wants Power BI dashboards built on a MySQL datamart (also ETL-loaded). The two schemas differ, there is no documented mapping between them, and the migration will be repeated for many dossiers. The tool must therefore capture migration knowledge in a reusable way (skills, overrides file) rather than as one-off scripts.

A LangChain Deep Agents-based agent gathers dossier metadata from MSTR, schema metadata from Snowflake and the MySQL datamart, decides how each dossier field/metric maps to the datamart, produces the Power BI artifacts, and writes a summary report (data gathered, mappings with evidence, assumptions, implementation details, review flags).

## 2. Goals, non-goals, anti-goals

Goals
- One dossier per run; CLI input is a dossier ID or name.
- Produce a valid PBIP folder (semantic model in TMDL, report in PBIR) that opens in Power BI Desktop.
- Map MSTR attributes → columns, metrics → DAX measures, filters/selectors → slicers/filters, visualizations → closest Power BI visuals, pages → pages (best effort).
- Every mapping carries evidence and a confidence level. Low confidence is flagged, not hidden.
- REPORT.md per run: data gathered, mappings, assumptions, DAX translations, unmapped items, manual-verification checklist.
- Repeatable: a mapping overrides file takes priority over agent guesses; confirmed answers from interactive runs are saved back to it.
- Works with flat or star-schema MySQL datamarts.

Non-goals
- Publishing to Power BI Service (no Fabric; no Power BI API credentials needed). Deliverable is the PBIP folder.
- Pixel/styling fidelity. Default theming; same data, filters and layout structure.
- Batch mode in v1 (design keeps run folders independent so a batch loop can be added later).
- Automated numeric validation (MSTR vs Power BI results) and automated validation in Power BI Desktop: deferred.
- Per-user MSTR security filters, personalised views: out of scope; the default unfiltered dossier view is migrated. Prompts become slicers where possible.
- Import-vs-DirectQuery configuration for the Service/gateway: target is Desktop use for now; Import mode default.

Anti-goals (failures even if technically working)
- Inventing a MySQL column that does not exist, or silently dropping a dossier element. Anything unmapped/untranslatable becomes a visible placeholder plus a flag in REPORT.md.
- Writing secrets into run folders, REPORT.md, logs or fixtures.
- LLM hand-writing TMDL/PBIR text (schema-sensitive files are produced by deterministic code only).

## 3. Constraints and environment facts

- MSTR version 11.3.1260.01867. Library and REST APIs are used; exact dossier-definition endpoints must be confirmed against this server at build time. Dev project ID `2B56FACA0046FBDB54EBEDA9229C93DD`. Sample dossiers: `B94CD5C0834E941FC3C4A9A9E1344716` and `C972814A71470DB22993DBB3DDDC514F` (two, not three; no "hard" sample, so advanced-feature handling is tested with synthetic fixtures).
- Dossiers read from **Snowflake views** (not cubes/files). Lineage: MSTR object → Snowflake view column → (via view DDL) underlying tables. The tool should read view definitions (e.g. `GET_DDL`) when helpful.
- No documented or explicit relationship between Snowflake and MySQL schemas; the agent relies on judgement over names, types and column profiling, and must present evidence.
- No Fabric/Premium: Fabric REST item APIs and XMLA are unavailable. Output is PBIP files; validation in Desktop is manual (deferred).
- Everything (MSTR, Snowflake, MySQL, LLM service) is reachable over the internet from the machine running the tool.
- Credentials are in `mstr_creds.json`, `snowflake_creds.json`, `mysql_creds.json` (currently in the parent folder of the repo, outside git). The repo must `.gitignore` these and the config loader must accept their location as a setting. Their contents are never printed or logged.
- LLM: in-house OpenAI-compatible service, model `anthropic.claude-sonnet-4-6` (see §6).
- Test fixtures: user approved saving anonymised dossier definitions and schema metadata as offline fixtures.

## 4. Approaches considered (how to produce the Power BI artifacts)

| # | Approach | Trade-offs |
|---|---|---|
| A | Generate PBIP (TMDL semantic model + PBIR report) with deterministic code from an agent-produced spec; deliver folder for manual open/publish | Text-based, schema-validated, no Fabric needed, scales to any layout. PBIR/TMDL are newer formats; must track Desktop version. **Chosen.** |
| B | Clone a template report via classic REST API and rebind | Needs Power BI API access and publishing; only fixed layouts; cannot generalise. Rejected. |
| C | Generate `.pbix` directly | Undocumented binary format, fragile. Rejected. |
| D | Fabric item-definition API / XMLA publish | Needs Fabric/Premium, which is not available. Possible future add-on (the same TMDL/PBIR output can be pushed later). |

Agent split: the LLM decides meaning (mapping, DAX, visual choice); deterministic code does every API call and every file write.

## 5. Architecture

Pipeline, each stage writing an artifact into `runs/<dossier>/`:

```
01_dossier.json   normalized MSTR inventory (pages, visuals, attributes, metrics, filters, formulas)
02_schemas.json   Snowflake tables/views used (incl. view DDL) + MySQL datamart metadata + optional profiles
03_mapping.json   MSTR object → Snowflake column → MySQL column, with confidence + evidence
04_spec.json      intermediate report spec (Pydantic-validated): tables, columns, relationships, measures (DAX), pages, visuals, slicers
pbip/             compiled output (<name>.pbip, .SemanticModel/ TMDL, .Report/ PBIR)
REPORT.md         summary, assumptions, review flags, manual-verification checklist
```

Agent (LangChain Deep Agents `create_deep_agent`; uses built-in planning todos, virtual filesystem and `task` subagents; verify exact API against installed version):

- **Orchestrator**: plans, delegates, calls compile/validate, writes REPORT.md.
- **Subagents** (isolated context): `dossier-analyst`, `schema-mapper`, `metric-translator`, `report-designer`, `reviewer`.
  - `schema-mapper` is the hardest: uses lineage from MSTR, names/types, profiling and optional business notes; emits confidence + evidence.
  - `reviewer` runs validators and checks coverage (every dossier object is mapped or explicitly flagged) and sends fixes back.
- **Skills** (SKILL.md folders loaded on demand): MSTR metric patterns → DAX; MSTR visualization → Power BI visual mapping; PBIR/TMDL conventions; mapping-confidence rubric; REPORT.md template. New migration knowledge lands in skills, not code.

Tools (deterministic, read-only):
- MSTR: dossier definition; attribute/metric/filter definitions; SQL view/lineage.
- Snowflake: list/describe tables and views, view DDL, limited row sampling.
- MySQL: list/describe tables, column profiling (distinct count, min/max, null rate), limited sampling.
- `compile_pbip(spec)`: spec → TMDL + PBIR.
- `validate_pbip()`: JSON-schema validation of PBIR and TMDL parse.

Interaction mode (option C): autonomous by default (best guess, marked "needs review"); `--interactive` flag pauses for low-confidence mappings or untranslatable metrics using Deep Agents human-in-the-loop (interrupt) support. Confirmed answers are written back to the overrides file.

Flat vs star datamart: the spec carries a per-table role (fact / dimension / flat). Relationships are created only where they exist or are justified; measures are DAX over columns.

## 6. LLM access

Reference implementation: `digital-ai/k6i-predictive-analytics-service`, `utils/auth.py` and `utils/llm.py`. The tool re-implements this pattern in its own small module (does not import from that repo).

- Auth: OAuth2 client credentials. Fetch `{platform_url}/identity/accounts/{realm}/.well-known/openid-configuration/`, POST `client_id`, `client_secret`, scopes `openid dai-svc` to `token_endpoint`, read `access_token`.
- Client: `langchain_openai.ChatOpenAI(base_url=llm_service_url, model=..., api_key=<bearer>, default_headers={"X-Digitalai-Account-ID", "X-Digitalai-AppName"}, temperature=0, max_completion_tokens=8096)`.
- Settings: `platform_url`, `realm` (default `digitalai`), `platform_login_id`, `platform_login_secret` (secret), `scopes` (default `openid dai-svc`), `llm_service_url`, `account_id`, `app_name`, `model_name` (`anthropic.claude-sonnet-4-6`), optional `temperature`, `max_completion_tokens`, timeout, retries. Secrets from env/`.env`; the rest from `config.yaml`.
- Token refresh: the sample fetches one token; long agentic runs need automatic refresh (callable api key if supported by the installed `langchain-openai`, else rebuild client near expiry).
- Preflight: at startup get a token and make one tiny tool-calling request; fail early with a clear message.
- Retry transient 5xx/429. One model for all agents; per-subagent model override left available.
- Large outputs (TMDL/PBIR) are never generated inside a single LLM reply (completion limit 8096); compile code writes them.
- Data sent to the LLM: dossier inventory, lineage, MySQL/Snowflake metadata (always); column profiles and sample rows, overrides, business notes (optional; sampling can be disabled/limited by setting).

## 7. Inputs

One-time config: MSTR (base URL, project ID, credentials), Snowflake (account, warehouse, database, schema(s), role, credentials; read-only), MySQL (host, port, database, read-only user), LLM settings (§6). Credentials come from the three `*_creds.json` files and/or env.

Per run: dossier ID or name (required); `--interactive`; output folder (default `runs/<dossier>/`); import/DirectQuery mode (default import).

Optional hints: MySQL schema/table scope; mapping overrides file; free-text business notes.

## 8. Decisions already made by the user

- Reusable tool, one dossier per run.
- PBIP folder output, manual open and publish, no Fabric.
- Option C interaction (autonomous default, `--interactive` flag).
- In-house LLM `anthropic.claude-sonnet-4-6`.
- Mapping Snowflake ↔ MySQL by LLM judgement with evidence; best effort for unsupported MSTR features and fidelity; validation in Desktop deferred.

## 9. My calls (user did not specify; please check)

- Python ≥3.11, `uv`, Typer CLI, Pydantic spec models; `mstrio-py` if it supports 11.3.1260 cleanly, else plain REST; `snowflake-connector-python`; `pymysql` or `mysql-connector-python`.
- Per-table role detection (fact/dimension/flat) from metadata + profiling.
- Unmappable item → placeholder visual/column + flag; never fabricate.
- Overrides file is YAML, keyed by MSTR object ID/name.
- Offline tests against saved fixtures; live tests optional and opt-in.

## 9b. Additional calls from the builder review (mine; please check)

- **Generality vs samples:** the tool must work on arbitrary dossiers. The two samples are for development and offline tests; synthetic fixtures covering selectors, panel stacks, prompts, derived/level metrics and advanced visuals are a core workstream.
- **v1 acceptance bar:** the PBIP opens in Power BI Desktop without errors, every visual/measure binds to a column that exists in the MySQL datamart (or is an explicit placeholder), and REPORT.md lists every flagged/low-confidence item plus a manual-verification checklist. Matching MSTR numbers is not part of v1.
- **First spike:** stage 1 (MSTR ingestion) is the riskiest assumption. The first implementation task probes the 11.3.1260 server (dossier definition, visualization types, filters/selectors, metric formulas, SQL view). If the REST API cannot return something essential, the fallback is a different ingestion path (e.g. dossier export) and the design is revisited.
- **MySQL connection in the PBIP:** the generated M uses Power BI's MySQL connector (`MySQL.Database(host, database)`); Desktop needs MySQL Connector/NET installed (noted in REPORT.md). Host and database name are written into the PBIP; user/password never are; Desktop prompts for credentials on first open.
- **LLM data sharing:** column profiles are aggregates only (counts, min/max, null rate) and are on by default; raw sample rows are **off** by default, enabled by a setting with a row limit.
- **Deep Agents:** a firm requirement from the user. The preflight tool-calling check protects against endpoint gaps.
- **Fixtures:** anonymise by replacing dossier/object display names and any sampled values; keep structural shape (types, nesting). Fixtures are committed; credentials and raw samples never are. Runs folders are git-ignored.
- **Unsupported MSTR constructs:** best effort per the user; placeholder plus flag is acceptable for all of them.

- **Power BI Desktop target:** product version 2.159.1231.0 (26.10), x64. The user opens the generated PBIP manually and reports back; the builder targets the PBIR/TMDL formats that this version supports (whether PBIR needs enabling as a preview feature is to be confirmed at build time).

## 10. Left to the builder

Exact MSTR endpoints and response shapes; PBIR/TMDL schema versions to target (match the installed Power BI Desktop); Deep Agents API details and version pin; spec schema fields; confidence rubric details; how view DDL is parsed for lineage; project layout and packaging; fixture anonymisation approach.

## 11. Deferred / future

Numeric validation (MSTR query vs MySQL SQL); automated Desktop checks; batch mode; Fabric/XMLA publish; DirectQuery/gateway settings; styling fidelity.
