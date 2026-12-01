# Vendored Microsoft JSON schemas (PBIP / PBIR)

These files are unmodified copies from https://github.com/microsoft/json-schemas. They were taken
at commit `1abf6c62414eb5e9acc5acd2a6a93ebf0ab19964` (main, 2026-11-27) and fetched on 2026-12-01.
The folder layout mirrors the published URLs:
`fabric/...` here is `https://developer.microsoft.com/json-schemas/fabric/...`
(raw source: `https://raw.githubusercontent.com/microsoft/json-schemas/<commit>/fabric/...`).

Licence: MIT, Copyright (c) Microsoft Corporation. The full text is in
`LICENSE-microsoft-json-schemas.txt`.

## Schemas referenced by our output

| File written | Schema |
| --- | --- |
| `<name>.pbip` | `fabric/pbip/pbipProperties/1.0.0/schema.json` |
| `.platform` (Report and SemanticModel) | `fabric/gitIntegration/platformProperties/2.0.0/schema.json` |
| `definition.pbism` (Task 6) | `fabric/item/semanticModel/definitionProperties/1.0.0/schema.json` |
| `definition.pbir` | `fabric/item/report/definitionProperties/2.0.0/schema.json` |
| `definition/version.json` | `fabric/item/report/definition/versionMetadata/1.0.0/schema.json` |
| `definition/report.json` | `fabric/item/report/definition/report/3.3.0/schema.json` |
| `definition/pages/pages.json` | `fabric/item/report/definition/pagesMetadata/1.1.0/schema.json` |
| `definition/pages/*/page.json` | `fabric/item/report/definition/page/2.1.0/schema.json` |
| `definition/pages/*/visuals/*/visual.json` | `fabric/item/report/definition/visualContainer/2.9.0/schema.json` |

The schemas above `$ref` these files, which are vendored as well:

- `fabric/item/report/definition/visualConfiguration/2.3.0/schema-embedded.json`
- `fabric/item/report/definition/filterConfiguration/1.3.0/schema-embedded.json`
- `fabric/item/report/definition/formattingObjectDefinitions/1.5.0/schema.json`
- `fabric/item/report/definition/semanticQuery/1.4.0/schema.json`

## Resolving references

All schemas are JSON Schema draft-07. Relative `$ref`s resolve against the file's published URL.
A validator should register each file under two URLs: its path-derived URL
(`https://developer.microsoft.com/json-schemas/` + path) and its `$id`. Note that the two
`schema-embedded.json` files declare `$id` `.../schema.embedded.json` (with a dot), while the
references to them use the hyphenated file name. `tests/conftest.py` shows how to set this up
with `jsonschema` + `referencing`.

## Why these versions

The target is Power BI Desktop 2.159.1231.0 (October 2026 release, "26.10"). For each PBIR
schema we chose the newest version released by May 2026, which leaves four or more monthly
releases of margin. Desktop loads older PBIR versions and upgrades them when it saves.
The CHANGELOG.md beside each schema upstream lists release months. The newer versions
(visualContainer 2.10–2.13) only bump the embedded `visualConfiguration` version.
