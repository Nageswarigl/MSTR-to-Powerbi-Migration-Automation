---
name: pbir-tmdl-conventions
description: What the mstr2pbi TMDL/PBIR compilers expect in the report spec (04_spec.draft.json) - table/column naming, the one-table-name-equals-MySQL-table rule, data type mapping, binding refs as objects, measures, relationships, placeholders and limits.
---

# Report spec conventions (what the compilers need)

You never write TMDL or PBIR. You write `/04_spec.draft.json`; the tool
`compile_pbip_from_spec` validates it (Pydantic `ReportSpec`), converts bindings, checks
every table/column against MySQL, writes `/04_spec.json` and compiles `/pbip/`.

## Shape

```json
{
  "name": "<dossier name>",
  "include": ["/measures.draft.json", "/spec_parts/pages_1.json"],
  "tables": [{"name": "fact_sales", "role": "fact", "columns": [
      {"name": "amount", "data_type": "decimal(18,2)", "source_column": "amount"}]}],
  "relationships": [{"from_table": "fact_sales", "from_column": "customer_id",
                     "to_table": "dim_customer", "to_column": "customer_id",
                     "cardinality": "many_to_one"}],
  "measures": [{"name": "Revenue", "table": "fact_sales", "dax": "SUM('fact_sales'[amount])",
                "source_mstr_id": "ABC...", "flagged": false}],
  "pages": [{"key": "K1", "name": "Overview", "visuals": [
      {"key": "W1", "kind": "bar_chart", "title": "Revenue by region",
       "position": {"x": 0, "y": 0, "width": 600, "height": 350},
       "bindings": {"category": [{"table": "dim_region", "column": "region_name"}],
                    "values": [{"measure": "Revenue"}]}},
      {"key": "W2", "kind": "field:text", "title": "Header text",
       "position": {"x": 0, "y": 360, "width": 600, "height": 40}, "placeholder": true}]}],
  "flags": ["..."]
}
```

`mysql_host` and `mysql_database` are filled from configuration by the tool. Unknown keys
are rejected (`extra=forbid`), except `note` on measures (moved to flags) and `include`.
`include` parts are objects holding any of the list keys `tables`, `relationships`,
`measures`, `pages`, `flags`; they are appended. Use parts to keep each write small.

## Rules that break the build if ignored

1. **`TableSpec.name` == the MySQL table name, exactly** (case, spaces, everything). The
   Power Query source navigates `Item="<TableSpec.name>"`. Never rename a table, never
   prettify it. Display-friendly names are not supported in v1.
2. `source_column` is the exact MySQL column; `name` is the model column name (keep it
   equal to `source_column` unless you have a reason; it must be unique per table).
3. Every table needs at least one column. Include every column a visual, measure or
   relationship uses -- and only columns that exist in `/02_schemas.json`.
4. Measure names are unique across the model and differ from the column names of their
   table. `measure.table` must be a declared table.
5. Relationship endpoints must be declared columns. Default `many_to_one` (fact ->
   dimension); `one_to_one` and `many_to_many` are allowed. Flat datamarts: none.
6. Bindings: objects only -- `{"table": <TableSpec.name>, "column": <ColumnSpec.name>}`
   or `{"measure": <MeasureSpec.name>}`; `column` is the model column `name`, NOT
   `source_column`, and DAX column refs use `name` too. The tool builds the
   canonical refs (`'Table'[Column]`, `[Measure]`) with the same escaping the compiler
   uses; a ref to anything undeclared is an error. Placeholder visuals skip binding checks
   (give them no bindings).
7. Page keys unique; visual keys unique per page.
8. No ``` sequences in DAX; DAX is stored verbatim (multi-line is fine).

## Data types (`data_type` = the MySQL type from `/02_schemas.json`)

| MySQL type | model dataType |
|---|---|
| tinyint(1), bool, boolean, bit | boolean |
| tinyint, smallint, mediumint, int, integer, bigint, year | int64 |
| decimal, numeric, float, double, real | double |
| date, datetime, timestamp, time | dateTime |
| char, varchar, text family, enum, set, json | string |
| blob, binary, geometry, anything else | string (converted to text, with a description) |

Numeric non-key columns get `summarizeBy: sum`; relationship keys and text get `none`.

## Validation

`validate_pbip_tool('/pbip')` checks JSON schemas, TMDL structure and that every visual
binding resolves to a model column/measure. ERRORs must be fixed; WARNINGs for
placeholders and flagged measures are expected and are reported in REPORT.md.
