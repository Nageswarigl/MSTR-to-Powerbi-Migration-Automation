# mstr2pbi: MicroStrategy dossier to Power BI migrator

`mstr2pbi` migrates one MicroStrategy (MSTR) dossier per run into a Power BI Project
(PBIP) folder that you open in Power BI Desktop and publish by hand. It is built on a
LangChain Deep Agents agent:

- **The LLM decides the meaning.** It maps MSTR attributes and metrics to MySQL
  datamart columns, translates metrics to DAX, chooses visuals and lays out pages.
- **Deterministic code does the rest.** It makes every API call and writes every
  TMDL/PBIR file.

Each run writes a `REPORT.md`. It lists:

- the data that was gathered;
- the mappings, with confidence and evidence;
- the assumptions made;
- the DAX translations;
- the items that were flagged or could not be mapped;
- a manual-verification checklist.

Design: `docs/superpowers/specs/2026-12-01-mstr-to-powerbi-migrator-design.md`.

## Install

Requires Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync                    # creates .venv and installs mstr2pbi + the locked dependencies
uv run mstr2pbi --help
```

Use `uv sync` (it installs the exact versions in `uv.lock`). `deepagents`, `langgraph`,
`langchain-core` and `langchain-openai` are pinned to the tested release lines because the
agent wiring depends on their pre-1.0 / fast-moving APIs.

Without uv: `python -m venv .venv && .venv/bin/pip install -e .`, then run `.venv/bin/mstr2pbi`.

## Configuration

`mstr2pbi` reads its settings from three places.

1. **`config.yaml`.** Copy `config.example.yaml` to `config.yaml` and fill it in. It
   holds the MSTR `project_id`, the `llm:` settings (`platform_url`, `llm_service_url`,
   `account_id`, `app_name`, `model_name`, ...) and `sampling:`. No secrets go in this
   file. Pass a different file with `--config PATH` or set `MSTR2PBI_CONFIG`.
2. **Credentials files.** These are `mstr_creds.json`, `snowflake_creds.json` and
   `mysql_creds.json`, each a flat JSON object. `config.example.yaml` lists the expected
   keys.
   - They are read from `--creds-dir PATH`. You can also set `MSTR2PBI_CREDS_DIR`. If
     neither is set, they are read from the config file's folder.
   - Keep them outside the repository. `*_creds.json` is git-ignored, and the tool never
     prints or logs their contents.
3. **Environment variables for the LLM service.**
   - `PLATFORM_LOGIN_ID`: the OAuth client id.
   - `PLATFORM_LOGIN_SECRET`: the client secret.

   A `.env` file is not loaded automatically, so export them in your shell.

Optional settings in `config.yaml`:

- `mysql.connect_timeout`: seconds to wait for a MySQL connection (default 10). An
  unreachable server fails fast.
- `mysql.read_timeout`: seconds a MySQL read or write on an open connection may take
  (default 120; used for both).
- `snowflake.login_timeout` / `snowflake.network_timeout`: seconds for the Snowflake login
  (default 60) and for each network request (default 120). They can also be set in
  `snowflake_creds.json`; existing files without them keep working.
- `sampling.profiles`: aggregate column profiles (distinct count, min/max, null rate) are
  sent to the LLM. Default `true`.
- `sampling.sample_rows`: raw sample rows. Default `0`, which means none are sent.

## Privacy: what reaches the LLM and REPORT.md

- Never: passwords, keys, tokens or other credentials (they are redacted from every tool
  result, log line and artifact).
- Metadata: dossier structure, object names and IDs, metric formulas, lineage SQL,
  Snowflake view DDL and MySQL table/column names and types.
- Dossier configuration that can contain business values: filter and selector `values`
  (the selected element names) and each visualization's `viewFilterSummary` /
  `metricLimitSummary` come from the dossier definition and reach the LLM and
  `REPORT.md`. These are dossier settings, not row samples.
- Column profiles: with `sampling.profiles: true` (the default) profiling runs
  `COUNT(DISTINCT)`, `MIN`, `MAX` and null counts over the **full** MySQL tables, and
  the results (including the min/max values) are sent to the LLM. Set
  `sampling.profiles: false` to disable profiling.
- Raw rows: only when `sampling.sample_rows` is greater than 0 (default 0: none).

## Check connectivity first

```sh
uv run mstr2pbi preflight                    # LLM only: token + one tool-calling request
uv run mstr2pbi preflight --check-sources    # plus MSTR login/logout, Snowflake and MySQL list-tables
```

Each system prints `PASS` or `FAIL (<exception class>) - <hint>`. Host names, user names
and credentials are never printed. The exit code is 0 when every check passes and 1
otherwise.

If MySQL fails with `OperationalError`, the server is usually not reachable from your
machine. Check your network or VPN, and ask for your IP to be added to the server's
allow-list.

## Migrate a dossier

```sh
uv run mstr2pbi migrate B94CD5C0834E941FC3C4A9A9E1344716 --creds-dir ..
uv run mstr2pbi migrate "Sales Overview" --notes "Revenue is net of tax; region = sales territory"
```

`DOSSIER` is a 32-character dossier ID or an exact dossier name (case-insensitive). If a
name matches several dossiers, the tool prints the candidate IDs and names to stderr and
exits with code 2. Re-run with one of the IDs.

| Option | Meaning |
| --- | --- |
| `--interactive`, `-i` | Pause and ask you about low-confidence mappings or metrics that cannot be translated (see below). |
| `--out PATH` | Run folder. It must be new or empty. Default: `runs/<dossier name>/`. |
| `--mode import\|directquery` | Storage mode. Default `import`, the only fully supported mode. See *Known limitations* for `directquery`. |
| `--config PATH` | Config YAML. Default `./config.yaml`. |
| `--creds-dir PATH` | Folder that holds the three `*_creds.json` files. |
| `--overrides PATH` | Mapping overrides file. Default: `overrides.yaml` in the config file's folder, which is the current directory when you use the default config. |
| `--notes TEXT` | Free-text business notes passed to the agent. |
| `--verbose`, `-v` | Debug logging to stderr. Known secret values and Bearer/Authorization values are redacted from every log line. |

Order of work:

1. Load the settings.
2. Run the LLM preflight. If it fails, the tool stops before touching any data source.
3. Log in to MSTR and resolve the dossier.
4. Create the run folder.
5. Run the agent. It reads MSTR, Snowflake and MySQL read-only.
6. Validate the PBIP and render `REPORT.md`.
7. Print a summary: run folder, `.pbip` path, error and warning counts, and the number
   of flagged items.

The MSTR session is always logged out and the database connections are always closed,
even when a step fails.

The dossier name is sanitised before it becomes the folder name. Path separators, NUL,
control characters, leading dots and Windows reserved names are replaced or removed, so
the folder always stays inside `runs/`. If `runs/<name>/` already holds a previous run,
that folder is renamed to `runs/<name>.prev-<UTC timestamp>/`. Old outputs are therefore
never mixed with new ones.

### Interactive mode

With `--interactive`, the agent can pause the run in two ways:

- **`ask_user`.** The question is printed and you type an answer. The answer goes back to
  the agent.
- **`confirm_mapping`.** A proposed mapping is shown, for example
  `MSTR object Revenue (ID) -> MySQL column sales.amount`. You answer:
  - `a` (approve): the mapping is saved to the overrides file.
  - `e` (edit): you are prompted for the table, column and note, and your edited
    mapping is saved.
  - `r` (reject): nothing is saved and your reason goes to the agent.

The conversation is held in memory. If you abort with Ctrl-C, the session is closed and
`REPORT.md` is still rendered, but answers you have not yet confirmed are lost. Confirmed
overrides are already on disk.

### Overrides file

The overrides file is YAML keyed by MSTR object ID (or name). Overrides always win over
the agent's guesses. Confirmed answers from interactive runs are appended here, and
existing entries and comments are kept.

```yaml
# overrides.yaml
"8D679D4B11D3E4981000E787EC6DE8A4":
  mysql_table: "fact_sales"
  mysql_column: "net_amount"
  note: "confirmed by finance"
```

## Run folder layout

```
runs/<dossier name>/
  01_dossier.json        normalised MSTR inventory (pages, visuals, attributes, metrics, filters)
  01_inventory.md        the dossier analyst's notes
  02_schemas.json        Snowflake views (incl. DDL) + MySQL tables/columns/profiles used
  03_mapping.json        MSTR object -> Snowflake column -> MySQL column, confidence + evidence
  04_spec.json           validated report spec (tables, relationships, measures, pages, flags)
  *.draft.json           the agent's drafts (03_mapping.draft.json, 04_spec.draft.json, measures.draft.json)
  pbip/<name>.pbip       the Power BI project (+ <name>.SemanticModel/ TMDL, <name>.Report/ PBIR)
  validation.json/.txt   PBIP validator output
  report_notes.md        agent narrative (+ tool notes appended by the CLI)
  sources/               large raw tool results (credentials are redacted)
  REPORT.md              the migration report (8 sections)
```

`runs/` is git-ignored.

## Open the PBIP in Power BI Desktop

The target is Power BI Desktop 2.159 (October 2026), x64.

1. Install **MySQL Connector/NET** on the Desktop machine. The generated model uses
   Power BI's MySQL connector (`MySQL.Database(host, database)`).
2. Open `runs/<name>/pbip/<name>.pbip` in Power BI Desktop. If Desktop asks you to enable
   the PBIP/PBIR preview features, enable them and reopen the project.
3. When Desktop prompts for credentials, enter the MySQL user and password. The project
   stores the host and database name only, never a user or password.
4. Refresh. Then work through the *Manual-verification checklist* in `REPORT.md`:
   placeholder visuals, flagged measures, low-confidence mappings, and a comparison of key
   numbers with MSTR.
5. Publish manually. The tool never publishes.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | A PBIP was produced and validation found no errors. |
| 1 | Configuration or usage problem: missing or invalid config or creds, `--out` not empty, or a failing `preflight` check. Also an unexpected error before the run folder exists (printed as `Unexpected error (<class name>)`). |
| 2 | The dossier name is ambiguous; the candidates are printed to stderr. Typer also uses 2 for command-line usage errors, such as an unknown `--mode`. |
| 3 | Dossier not found. |
| 4 | A PBIP was produced but the validator reports errors (see `validation.txt` and `REPORT.md`), or the validator itself crashed (`Validation failed (<class name>)`). |
| 5 | No usable PBIP: the agent produced none, the agent run crashed or was aborted, or an unexpected error happened after the run folder was created. `REPORT.md` is still rendered for diagnosis. |
| 6 | LLM preflight failed (authentication, endpoint, or no tool calling). No data source was touched. |
| 7 | MSTR login or lookup failed (for example network, credentials or project). |

## Known limitations

- **Out of scope (spec §2 non-goals):**
  - publishing to the Power BI Service or Fabric;
  - pixel or styling fidelity;
  - batch mode;
  - automated numeric validation against MSTR;
  - automated checks in Desktop;
  - per-user security filters and personalised views.
- **`--mode directquery` is untested.** The mode is passed to the agent and recorded as a
  flag in `04_spec.json` and as a tool note in `REPORT.md`. The compiled model still uses
  Import partitions. Switch the storage mode in Desktop if you need DirectQuery.
- **Live paths not yet verified.**
  - The LLM path has not been run live, because the in-house credentials were not
    available while the tool was built. Prompt quality and tool calling on
    `anthropic.claude-sonnet-4-6` have not been tested.
  - The MySQL live path has not been verified either: the connection failed from the
    development machine with `OperationalError`.
  - The MSTR and Snowflake read paths were verified live.
- **Multi-chapter dossiers.** Chapters are flattened into pages, named
  `<chapter> / <page>` when there are several chapters. MSTR returns layout positions
  only for the loaded chapter, so visuals in the other chapters may get default grid
  positions and need rearranging.
- **Lineage SQL.** Code does not parse a dataset's SQL into view columns. Candidate views
  are extracted with a simple pattern, and the agent works out the column lineage and
  marks it for verification.
- **Interactive state** is kept in memory for one process; see *Interactive mode*.
- Unsupported MSTR constructs, such as custom visuals, rich text, panel stacks and some
  metric functions, become placeholder visuals or flagged measures. Each one is listed
  in `REPORT.md`.

## First live run checklist

1. `cp config.example.yaml config.yaml` and fill in the `llm:` settings (`platform_url`,
   `llm_service_url`, `account_id`, `app_name`) and `mstr.project_id`.
2. Export `PLATFORM_LOGIN_ID` and `PLATFORM_LOGIN_SECRET`.
3. `uv run mstr2pbi preflight --check-sources --creds-dir <folder with the *_creds.json files>`.
   Every line should print `PASS`. Fix any `FAIL` before you continue, especially MySQL
   (network, VPN or allow-list).
4. Run the autonomous migration:
   `uv run mstr2pbi migrate B94CD5C0834E941FC3C4A9A9E1344716 --creds-dir <folder>`
5. Run the interactive migration:
   `uv run mstr2pbi migrate C972814A71470DB22993DBB3DDDC514F --interactive --creds-dir <folder>`
6. For each run:
   - note the exit code;
   - open `pbip/<name>.pbip` in Power BI Desktop (see above);
   - read `REPORT.md`.
7. Report back:
   - any Desktop error messages (exact text);
   - visuals that are wrong or missing;
   - wrong mappings;
   - questions the agent asked that did not make sense.

   Do not include credentials. Also attach the run folder's `REPORT.md`, `validation.txt`
   and `report_notes.md`.

## Development

```sh
uv run pytest            # offline tests (fakes + a scripted model driving the real agent graph)
uv run pytest -m live    # opt-in live tests against real MSTR/Snowflake/MySQL
```
