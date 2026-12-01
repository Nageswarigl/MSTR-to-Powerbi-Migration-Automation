---
name: mstr-metric-to-dax
description: Translate MicroStrategy metric formulas (simple, derived, level/dimensionality, conditional, rank, running and transformation metrics like YTD) into DAX measures over the mapped MySQL columns, and decide when a metric must be flagged as not faithfully translatable.
---

# MSTR metric -> DAX

Input: metric formulas in `/01_dossier.json` (`metrics[].formula`, `kind` =
`metric` | `derived_metric`), lineage SQL in `/sources/mstr_lineage.json`, mappings in
`/03_mapping.json`. Output: `/measures.draft.json` =
`{"measures": [{"name", "table", "dax", "source_mstr_id", "flagged", "note"}]}`.

## DAX reference syntax (must match the compiler)

- Column: `'Table Name'[Column Name]` -- always quote the table; double `'` inside the
  table name (`'O''Brien'`); double `]` inside the column name (`[a]]b]`).
- Measure: `[Measure Name]` (double `]` inside the name).
- `table` of a measure = an existing MySQL table name (usually the fact table).
- Measure names must be unique and must not equal a column name of their table. Use the
  MSTR metric name.

## Simple metrics

| MSTR | DAX |
|---|---|
| `Sum(Revenue)` | `SUM('Fact'[revenue])` |
| `Count(Customer)` / `Count<Distinct=True>(Customer)` | `COUNT('Fact'[customer_id])` / `DISTINCTCOUNT('Fact'[customer_id])` |
| `Avg`, `Min`, `Max` | `AVERAGE`, `MIN`, `MAX` |
| `Sum<UseLookupForAttributes=False>(x){~+}` | `SUM(...)`: parameter blocks and `{~+}` (report level) are the default in DAX |
| data-import metric (formula "null"), value read from SQL column `X` | aggregate the mapped MySQL column: `SUM`, unless the SQL shows `COUNT(DISTINCT ...)`/`AVG`; read the dataset SQL |

## Derived metrics (`kind: derived_metric`, `um: true`)

Arithmetic over other metrics: translate each operand to its measure and combine.
`([Revenue] - [Cost]) / [Revenue]` -> `DIVIDE([Revenue] - [Cost], [Revenue])`.
Always use `DIVIDE(a, b)` for division (no divide-by-zero errors).

## Conditional metrics

`Case((A < B), 1, 0)` per row -> `SUMX('Fact', IF('Fact'[a] < 'Fact'[b], 1, 0))` when A/B
are columns; when A/B are metrics -> `IF([A] < [B], 1, 0)` (evaluated at the visual's
grain). Metric with a filter (conditionality) -> `CALCULATE([Base], 'Dim'[col] = "x")`.
If the filter is a saved MSTR filter you cannot read, flag.

## Level (dimensionality) metrics

- `{~+}` / report level: plain measure.
- `{Region+}` with grouping "standard" at a higher level than the visual:
  `CALCULATE([Base], ALLEXCEPT('Dim', 'Dim'[Region]))` (star) or
  `CALCULATE([Base], REMOVEFILTERS('Fact'), VALUES('Fact'[region]))` (flat).
- `{^}` / grand total: `CALCULATE([Base], ALLSELECTED())` (or `ALL('Fact')` when the MSTR
  level ignores filters too).
- Filtering "ignore"/"absolute" variants are approximations: flag them.
- Percent to total: `DIVIDE([Base], CALCULATE([Base], ALLSELECTED('Dim'[attr])))`.

## Rank, running and moving

- `Rank<BreakBy={Region}, ASC=False>(Revenue)` ->
  `RANKX(ALLSELECTED('Fact'[product]), [Revenue], , DESC)` inside the break-by group
  (`CALCULATE(..., ALLEXCEPT(...))`). Which attribute is ranked depends on the visual:
  state the assumption and flag.
- `RunningSum(x)` / `RunningAvg` -> `CALCULATE([Base], FILTER(ALLSELECTED('Date'[date]),
  'Date'[date] <= MAX('Date'[date])))`; requires a date or sortable column: flag if none.
- `MovingAvg(x, n)` -> windowed `AVERAGEX(DATESINPERIOD(...))`: flag (needs a date table).

## Transformations (time intelligence)

YTD, MTD, QTD, previous year/month, year-over-year: DAX time intelligence needs a proper
date column (`TOTALYTD([Base], 'Fact'[order_date])`, `SAMEPERIODLASTYEAR`, `DATEADD`).
The datamart has no marked date table, so: use the mapped date column directly, set
`flagged: true`, note "time intelligence over <column> without a date table; verify".
If MSTR transformations use a fiscal calendar or lookup table -> BLANK() + flag.

## Must flag (never silently approximate)

- Any input column unmapped or low confidence in `/03_mapping.json`.
- Functions with no DAX equivalent (OLAP `NTile`, `Banding`, `ApplySimple`/pass-through
  SQL, `ApplyAgg`, statistical/financial functions) -> `BLANK()` or closest safe form,
  `flagged: true`, note with the original formula.
- Nested aggregation that changes grain (`Avg(Sum(x){Day}){Month}`) unless translated
  with `AVERAGEX(VALUES('Fact'[day]), [SumX])` -- still flag for review.
- Smart metrics (`isSmart`, totals computed differently) and metrics whose subtotal
  behaviour differs from SUM.

`note` must say what was assumed. Flagged measures are compiled with a
"NEEDS REVIEW" description and listed in REPORT.md.
