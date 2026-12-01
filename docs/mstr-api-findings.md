# MSTR REST API findings (spike, 2026-12-01)

Server: MicroStrategy Library 11.3.1260 (`/api/status` reports web 11.3.1260.00860J,
iServer 11.3.1260.01364). Probed read-only with the dev project and the two sample
dossiers. No objects were created or modified. Raw responses were kept outside the
repo; committed fixtures are anonymised derivatives (see `tests/fixtures/mstr/`).

Result: **not blocked**. Pages, visualization types, field bindings, layout positions,
selectors/filters, derived-metric formulas and lineage to physical Snowflake views are
all retrievable with plain REST. `mstrio-py` is not needed (not installed; plain
`requests` covers everything below).

## Base URL and auth

- The configured MSTR URL points at the Web servlet (`/MicroStrategy/servlet/mstrWeb`).
  The REST API is **not** under `/MicroStrategy/api` or `/MicroStrategyLibrary/api`
  (both 403 at the proxy) but under **`<scheme>://<host>/Library/api`**.
  The client derives `<scheme>://<host>/Library/api` from the configured URL unless the
  URL already contains `/api`.
- `POST /api/auth/login` with JSON `{"username", "password", "loginMode": 1}`
  (standard auth) → `204`, token in response header `X-MSTR-AuthToken`; the session
  cookie (`JSESSIONID`) must be kept, so use one `requests.Session`.
- Every later call sends headers `X-MSTR-AuthToken` and `X-MSTR-ProjectID`.
- `POST /api/auth/logout` → `204`.

## Finding a dossier by name

- `GET /api/searches/results?name=<name>&pattern=2&type=55&limit=50`
  (`pattern=2` = exact match, case-insensitive; `pattern=4` = contains-word, did not
  match full multi-word names). Response: `{"totalItems", "result": [{"id", "name",
  "type": 55, "subtype", "projectId", "owner", ...}]}`. Dossiers have
  `subtype == 14081` (other type-55 subtypes are classic documents).
- An argument that is a 32-character hex string is treated as an ID; no search.
- `GET /api/objects/{id}?type=55` returns object info (name, subtype, ancestors) and
  confirms existence (404 `ERR004` otherwise).

## Dossier definition (three calls are needed)

1. **`GET /api/v2/dossiers/{id}/definition`** (no instance needed) →
   `{id, name, datasets[], currentChapter, chapters[]}`.
   - `datasets[]`: `{id, name, availableObjects[{id, name, type: attribute|metric,
     forms[{id, name, dataType, baseFormCategory, baseFormType}]}], rows, columns,
     pageBy}`.
   - `chapters[]`: `{key, name, pages[], filters[]}`. Chapter `filters[]` = filter
     panel: `{key, name, summary, source{id, name, type: 12}, selectorType
     ("attribute_element_list", ...), displayStyle, hasAllOption, targets[],
     multiSelectionAllowed, synchronizedAcrossChapter, currentSelection{selectionStatus,
     allSelected, elements[{id, name}]}}`.
   - `pages[]`: `{key, name, visualizations[{key, name, visualizationType, selector?}],
     fields[{key, name, fieldType: text|shape|image...}], selectors[] (same shape as
     filters, `targets[{key}]` = visualization keys), panelStacks[{key, name,
     panels[{key, name, visualizations[]}], currentPanelKey}]}`.
   - A visualization used as a filter carries `selector{visualizationKey,
     selectorType: "visualization_as_filter", targets[], currentSelection{expression}}`.
   - Visualization types seen: `grid`, `comparison_kpi` (custom vis), `kpi`,
     `bar_chart`, `line_chart`, `heat_map`.
   - The v1 `GET /api/dossiers/{id}/definition` is a reduced form (no types); not used.
   - **Not in this response:** field bindings per visual, layout positions, metric
     formulas.
2. **`POST /api/dossiers/{id}/instances`** (body `{}`) → `201 {"mid": <instanceId>}`.
   This is a read operation (creates a transient execution instance, nothing in
   metadata). Then
   **`GET /api/v2/dossiers/{id}/instances/{iid}/chapters/{chapterKey}/visualizations/{vizKey}?limit=1`**
   → `{key, name, isGrid, visualizationType (missing for custom vis such as
   comparison_kpi), definition{grid{crossTab, metricsPosition, rows[], columns[],
   sorting, thresholds, viewFilterSummary?, metricLimitSummary?}}, data{...}}`.
   - `rows[]`/`columns[]` units: `{id, name, type: "attribute", forms[{id, name,
     dataType,...}], elements[...]}` or `{id: "000...0", name: "Metrics", type:
     "templateMetrics", elements[{id, name, type: "metric", derived?: true, dataType,
     numberFormatting, min, max}]}`.
   - `elements[].formValues` and `data` contain **real data values** → must be dropped
     or anonymised before saving fixtures (the client drops `data` and attribute
     `elements`).
   - Visual-level filters are only exposed as summary text (`viewFilterSummary`).
3. **`GET /api/dossiers/{id}/instances/{iid}`** (same instance) → the internal document
   model (~200 KB for a 4-page dossier):
   - `datasets{<datasetId>: {name, type: 3, st, att[{n, did, fs[...]}], mx[{n, did,
     t: 4, dt, um, isSmart, f, mexp}]}}`. Entries with `um: true` are dossier-level
     (derived) metrics; **`f` is the formula text** in MSTR syntax, e.g.
     `Sum<UseLookupForAttributes=False >([M1]){}` or `[M1] / [M2]` or
     `Case(([A] < [B]),1,0)`; `mexp` is a parsed form (`ft` function code, `args[{did,
     t}]`).
   - `defn.layouts[]` (one per chapter, `k` = chapter key, `loaded`):
     `units{<key>: {pnk (parent key), t (unit type), n, ttl, fmts{top, left, width,
     height (CSS px strings)}, vis{vn: custom vis name}}}`. Every visualization key and
     page key from the definition appears in `units`; positions are relative to the
     parent (page or panel). Only `loaded` layouts carry units: in a multi-chapter
     dossier the non-current chapters may need to be loaded separately (not observed in
     the samples; positions are optional in the model).
   - Also contains formatting/theme data that is not needed.

Prompts: `GET /api/documents/{id}/prompts` → `[]` for both samples (no prompted
dossiers available; prompts are covered by synthetic fixtures). `GET
/api/dossiers/{id}/prompts` is 404 on this version.

## Metric formulas and attribute forms

- Dossier-level derived metrics: instance payload `mx[].f` (above), and the
  `derived: true` flag on visualization metric elements.
- Dataset metrics in the samples are **freeform-SQL (data import) metrics**:
  `GET /api/model/metrics/{id}` → `{information, expression{text: "null"}, dimty,
  ...}`; the business logic lives in the dataset SQL, not in a metric expression.
  For schema metrics `expression.text` holds the formula.
- `GET /api/model/attributes/{id}` → 500 `8004ce05` "Unsupported Attribute" for
  data-import attributes; forms are taken from the definition (`availableObjects[].forms`)
  and from the dataset model below.
- `GET /api/objects/{id}?type=4|12` works for any metric/attribute (name, owner, path).

## Lineage to Snowflake

Datasets in both samples are type 3 reports with subtype 768, `sourceType:
custom_sql_free_form` (freeform SQL against Snowflake views). Two endpoints give the
physical lineage:

- **`GET /api/model/reports/{datasetId}`** →
  `{information, sourceType, dataSource{dataTemplate{units}, table{physicalTable{columns[{id,
  name, dataType{type, precision, scale}}], sqlExpression{tree{children[{variant{value:
  <SQL text>}}]}}}, attributes[{id, name, forms[{id, name, category, expression{tree{type:
  column_reference, objectId, name: <SQL output column>}}}]}], metrics[{id, name,
  dataType, expression{tree{type: column_reference, objectId, name}}}], dataSource{objectId,
  subType: db_role, name}}, grid{viewTemplate}}`.
  This maps every MSTR attribute form / metric to an output column of the freeform SQL.
- **`GET /api/dossiers/{id}/instances/{iid}/datasets/sqlView`** →
  `{datasets[{id, name, sqlStatement}]}`: the executed SQL for every dataset.
  The SQL selects from Snowflake views as `<schema>.<view>` (CTEs of the form
  `"x" as (select main."col", ... from <schema>.<view> main)` then a SELECT with
  `expr AS output_column`). Parsing `expr AS alias` against the CTE sources gives
  MSTR object → SQL output column → Snowflake view column; view DDL (Snowflake
  `GET_DDL`) continues the chain (later task).
- `GET /api/cubes/{id}` and `/api/v2/cubes/{id}` → 500 for these datasets (they are
  not cubes); `GET /api/model/cubes/{id}` → 403 (needs "Use Intelligent Cube Editor"
  privilege). For real cubes, use the model/cubes endpoint with that privilege or
  the sqlView of the instance.
- `GET /api/reports/{id}` / `/api/v2/reports/{id}` return the report grid definition
  (attributes/metrics with forms) but no SQL.

`MstrClient.get_lineage(dossier_id)` returns `{"datasets": [{id, name, source_type,
sql, columns[{id, name, data_type}], attributes[{id, name, forms[{id, name, column}]}],
metrics[{id, name, column}]}]}` built from the two calls above.

## Errors seen

- `ERR004` 404 for unknown object or route; `ERR002` 500 for cube calls on non-cubes;
  model API errors use `{"errors":[{"code","message"}]}`.
