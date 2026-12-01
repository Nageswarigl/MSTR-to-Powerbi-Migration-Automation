---
name: mstr-viz-to-powerbi
description: Map MicroStrategy dossier visualization types, fields and selectors to Power BI visual kinds and binding roles understood by the mstr2pbi PBIR compiler; says which MSTR visuals become placeholders.
---

# MSTR visualization -> Power BI visual

Use when writing pages/visuals in `/04_spec.draft.json`. `VisualSpec.kind` is a *spec
kind*; the compiler (`compile/pbir.py`, `VISUAL_KIND_MAP`) turns it into a PBIR
`visualType`. Kinds are normalised (lower case, `-` and spaces become `_`). Any kind not
in the table below, or `"placeholder": true`, produces a **text-box placeholder** that
shows the title and "Original MSTR visual type: <kind> - needs manual build".

## Step 1: MSTR type (from `/01_dossier.json`, `visual.mstr_type`) -> spec kind

| MSTR `mstr_type` | spec `kind` | Notes |
|---|---|---|
| `grid` | `table` (or `matrix` when it has attributes on both rows and columns) | grid metrics -> values |
| `bar_chart` | `bar_chart` (vertical clustered column) or `horizontal_bar` if the MSTR chart is horizontal | MSTR default bar is vertical |
| `line_chart` | `line_chart` | |
| `area_chart` | `area_chart` | |
| `pie_chart` / `ring_chart` | `pie_chart` / `ring_chart` | |
| `scatter_chart` / `bubble_chart` | `scatter_chart` / `bubble_chart` | |
| `heat_map` | `heat_map` (matrix) | closest standard visual; flag "heat map rendered as matrix" |
| `kpi` | `kpi` (card) | one metric per card |
| `comparison_kpi` | `comparison_kpi` (card) | card shows the main metric; flag the lost comparison/target |
| `gauge` | `gauge` | min/max/target roles |
| `treemap` | `treemap` | |
| selector / filter (page filters in `pages[].filters`) | `slicer` | bind the target attribute's mapped column |
| `QuillEditor` (rich text) | placeholder | VisualSpec has no body-text field |
| `field:text` | placeholder | text box content is not migrated; keep the title, flag it |
| `field:shape` | placeholder (or omit only if purely decorative AND you flag the omission) | |
| `field:image` | placeholder | images are not migrated |
| `sankey_diagram`, `network`, `map`, `geospatial`, any custom visual, `unknown` | placeholder | flag "custom/unsupported visual" |

Panel stacks (`raw.panel_stack`): Power BI has no panel stacks. Put the visuals of the
*current* panel on the page; visuals of other panels go to the same page (offset) or a
page named "<page> / <panel>"; flag the change. `binding_missing: true` visuals become
placeholders.

Visualization-as-filter (filter operator `visualization_as_filter`): Power BI
cross-filters by default; no slicer needed; mention it in report notes.

## Step 2: compiler kinds and roles (exact keys of `VISUAL_KIND_MAP`)

`table`, `grid`, `table_ex` -> tableEx (role Values: everything, columns then measures)
`matrix`, `crosstab`, `pivot`, `heatmap`, `heat_map` -> pivotTable (rows, columns, values)
`bar`, `clustered_bar`, `horizontal_bar` -> clusteredBarChart
`column`, `clustered_column`, `bar_chart`, `vertical_bar` -> clusteredColumnChart
`stacked_bar` -> barChart; `stacked_column` -> columnChart
`line`, `line_chart` -> lineChart
`area`, `area_chart` -> areaChart; `stacked_area` -> stackedAreaChart
`pie`, `pie_chart` -> pieChart; `donut`, `ring`, `ring_chart` -> donutChart
`scatter`, `bubble`, `scatter_chart`, `bubble_chart` -> scatterChart (category, legend, x, y, size)
`card`, `kpi`, `comparison_kpi` -> card (values: one measure)
`multi_row_card`, `multi_kpi` -> multiRowCard (values)
`gauge` -> gauge (values/y, min, max, target)
`slicer`, `selector`, `filter` -> slicer (values: one column; never a measure)
`treemap`, `tree_map` -> treemap (group, details, values)
`text`, `textbox`, `text_box` -> textbox showing only the title (use placeholder instead)

Binding role names (keys of `bindings`), per chart family:
- bar/column/line/area: `category` (MSTR rows/attributes), `series` (MSTR columns /
  break-by attribute), `values` (metrics).
- table: `values` (attributes first, then metrics, in MSTR order).
- matrix: `rows`, `columns`, `values`.
- pie/donut: `category`, `values`. scatter: `category`, `legend`, `x`, `y`, `size`.
- card/kpi: `values`. slicer: `values`. gauge: `values`, `min`, `max`, `target`.
- treemap: `group`, `details`, `values`.
Unknown role names are routed by ref type (column -> grouping role, measure -> value
role), so nothing is dropped, but use the names above.

Every binding is an object: `{"table": "<MySQL table>", "column": "<column>"}` or
`{"measure": "<measure name>"}`. Metrics bind as measures (create one per metric), not as
raw numeric columns.
RULE: the Y/Values roles of charts and cards (`values`, `x`, `y`, `size`, gauge `min`/`max`/`target`) must be MEASURES (`{"measure": ...}`), never bare columns; column refs belong only in the Category/Group/Rows roles (`category`, `series`, `legend`, `rows`, `columns`, `group`, `details`; table `values` and slicer `values` are the exceptions above).

## Step 3: layout

Copy `position` (x, y, width, height in px) from the dossier visual; missing position -> 2-column grid: visual i (0-based, page order) at x = (i % 2) * 610, y = (i // 2) * 360, width 600, height 350.
Pages keep the dossier page key and name, in order.
Dossier with no pages -> spec with no pages (the compiler adds a blank page and a note).
