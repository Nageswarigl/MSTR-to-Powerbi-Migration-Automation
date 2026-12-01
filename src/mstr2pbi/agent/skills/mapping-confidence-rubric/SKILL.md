---
name: mapping-confidence-rubric
description: Rubric for the confidence level (high, medium, low) and the evidence format of each MSTR object -> Snowflake -> MySQL mapping in 03_mapping.json, including when to flag and when to leave an object unmapped.
---

# Mapping confidence rubric

Every entry of `/03_mapping.draft.json` (models.Mapping):

```json
{"mstr_id": "8D67...", "mstr_name": "Region",
 "snowflake": {"table": "ANALYTICS.V_SALES", "column": "REGION_NAME"},
 "mysql": {"table": "dim_region", "column": "region_name"},
 "confidence": "high",
 "evidence": ["lineage: attribute form DESC -> SQL column REGION_NAME of V_SALES",
              "name: REGION_NAME ~ region_name (normalised exact)",
              "type: TEXT -> varchar(100)",
              "profile: 12 distinct values in both"],
 "flags": []}
```

## Levels

| Level | Required evidence |
|---|---|
| **high** | Lineage (MSTR -> SQL column -> Snowflake view column, from `/sources/mstr_lineage.json` and the view DDL) **and** a name match **and** a compatible type for the MySQL column. Or a user override (evidence "user override"). |
| **medium** | A name match (exact after normalising case/underscores/prefixes like `dim_`, `fact_`, or an obvious synonym) **or** a profile match (similar distinct count, min/max, null rate, value domain), with a compatible type -- but not both lineage and name. |
| **low** | Judgement only: semantic guess, partial name, several plausible candidates, type mismatch, or lineage that ends in an expression you could not follow. |

Name normalisation: lower case, strip `_`/spaces, drop `dim`/`fact`/`v`/`vw` prefixes and
`_id`/`_key`/`_desc`/`_name` suffix differences (note which you dropped).
Compatible types: text<->varchar/char/text; NUMBER(p,0)<->int/bigint; NUMBER(p,s)/FLOAT
<->decimal/double; DATE/TIMESTAMP<->date/datetime/timestamp.

## Evidence format

One short string per fact, prefixed by its kind: `lineage:`, `ddl:`, `name:`, `type:`,
`profile:`, `override:`, `note:` (business notes from the user), `judgement:`. Quote real
names exactly as returned by tools. No sample values beyond aggregates.

## Flags

- Anything not `high` gets at least one flag that says what a human should verify.
- Several candidates: pick the best, list the others in a flag.
- Attribute with ID and DESC forms: map the form the visual displays (usually DESC) and
  mention the ID column in evidence (useful for relationships/sorting).
- Metrics: map the base column the aggregation reads; the DAX comes from the
  metric-translator.
- **No candidate at all: `"mysql": null`, `"confidence": "low"`, a flag "no matching
  MySQL column found". Never invent a column.** The visual using it becomes a placeholder.
- `finalize_mapping` removes targets that do not exist and adds a flag; it also applies
  user overrides (they win, confidence high).

Interactive runs: ask the user (ask_user) for every low mapping and for medium ones with
competing candidates; save confirmed answers with confirm_mapping.
