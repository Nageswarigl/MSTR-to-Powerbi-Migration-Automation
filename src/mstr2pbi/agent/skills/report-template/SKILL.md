---
name: report-template
description: What the orchestrator writes into report_notes.md (the agent narrative merged into REPORT.md) and the REPORT.md sections it must support - summary, data gathered, mappings, DAX, assumptions, flagged items, implementation details and the manual-verification checklist.
---

# report_notes.md template

`/report_notes.md` is your narrative. The REPORT.md renderer (code) builds the tables
from `01_dossier.json`, `02_schemas.json`, `03_mapping.json`, `04_spec.json` and
`validation.json`, and merges your notes. So: explain decisions and context; do not
re-paste big tables. Never include credentials, tokens, connection strings or raw sample
rows.

REPORT.md sections (renderer): Summary; Data gathered; Mappings (table with confidence
and evidence); DAX translations; Assumptions; Unmapped / flagged items; Implementation
details; Manual-verification checklist. Write your notes under the same headings:

```markdown
# Migration notes: <dossier name> (<dossier id>)

## Summary
2-5 sentences: what was migrated, how many pages/visuals/measures, how many placeholders
and flagged items, validation result (errors/warnings), overall confidence.

## Data gathered
Sources used (MSTR dossier definition, lineage SQL, which Snowflake views and DDL, which
MySQL tables, whether profiles/samples were used) and any fetch errors.

## Mappings
Only the reasoning that is not obvious from the table: how lineage was followed, naming
conventions discovered (e.g. dim_/fact_ prefixes), ambiguous candidates and why one won,
overrides applied.

## DAX translations
Per non-trivial metric: MSTR formula -> DAX, and the assumption (level, filter context,
date column for YTD, ...). Every flagged measure with the reason.

## Assumptions
Numbered list (datamart grain, flat vs star, relationship choices, selector -> slicer
semantics, panel stacks flattened, positions copied in px, Import mode).

## Unmapped / flagged items
Every flag from the mapping and the spec, every placeholder visual (key, MSTR type,
reason), every dossier object left out. Nothing silently dropped.

## Implementation details
Tables and their roles, relationships, measure home tables, compile attempts and what
was fixed, compiler report notes (e.g. the empty-dossier blank-page note from
pbir.report_notes) and remaining validator warnings.

## Manual verification
Specific checks for a human: visuals to compare against MSTR, measures to verify, slicer
defaults to set, placeholders to rebuild by hand.
```

The renderer adds the generic checklist itself: open the `.pbip` in Power BI Desktop
2.159+, install MySQL Connector/NET if prompted, enter MySQL credentials when Desktop asks
(they are never stored in the project), refresh, compare numbers with the MSTR dossier,
rebuild placeholders, review every NEEDS REVIEW measure, then publish manually.
