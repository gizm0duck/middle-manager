# Template: matrix

A scorecard for a few dozen entities (stores, services, schools, sites), each scored on several metrics. Rows are
entities grouped by one attribute, columns are metrics, and every tile is shaded within its column so the deepest
shade is always the best value on the grid. A switcher sorts and colors by one view, a 0 to 1 blended score says
which metrics it averages, and measured columns sit apart from judged ones.

## When to use it, and when not to

Use it when:
- 10 to about 120 entities each have values on 3 to 10 metrics, and the question is "who is good at what"
- each metric has a clear better direction (or is plainly neither), so a shared good-to-bad scale is honest
- entities fall into 2 to 8 groups the reader will want to pick out (regions, teams, districts)

Use a sibling instead when:
- hundreds of records with one outcome and several categorical facets: `explorer`
- a handful of items compared head to head, or a treatment against a control: `comparison`
- the question is change over time across many series: `timeseries`
- the reader should be walked through a fixed argument: `story` or `narrative`

## Sections, in order

1. Kicker line and theme toggle, headline, dek, dummy-data note.
2. Fact tiles from `meta.tiles`.
3. Focus chips, one per group, each with up to two group values; then the "N of M in view. Showing: ... · Clear"
   line with an optional summed total.
4. The heat grid (left) with its takeaway heading, a generated caption, the view switcher, ramp legends and a
   table view. Each group gets its rows, a group average row and any annotations below it.
5. The detail card (right, sticky; below the grid under 1100 px): a ranking sentence, a bar per metric against
   the range with a median tick and rank, split into Measured, Judged and Blended, and an optional line chart.
6. Up to four small panels in a row, then a group table (metrics as rows, groups as columns) and a category table.
7. "How to read this" (generated from the metrics) beside Limits, then the footer.

## Data shape

Full schema: `templates/matrix.schema.json`. A compact example on a made-up topic:

```json
{
  "meta": {"title": "The three largest schools score lowest on class size", "dek": "Every school in the district on six measures. Click a zone to pick it out.",
           "simulated": true, "source": "District records", "period": "2025 school year",
           "tiles": [{"value": "31", "label": "Largest classes", "detail": "pupils per class at the biggest school, against 24 overall"}],
           "limits": ["Survey scores come from one survey wave."]},
  "noun": {"one": "school", "many": "schools"}, "group_noun": {"one": "zone", "many": "zones"},
  "category_noun": {"one": "level", "many": "levels"},
  "labels": {"group": {"n": "North zone", "s": "South zone"}, "category": {"el": "Elementary", "hi": "High"}},
  "metrics": [
    {"key": "pupils", "label": "Pupils", "unit": "enrolled", "better": "neither", "kind": "measured", "in_blend": false, "aggregate": "sum", "format": {"style": "integer"}},
    {"key": "size", "label": "Class", "name": "Class size", "unit": "pupils", "better": "lower", "kind": "measured", "in_blend": true, "format": {"style": "decimal", "dp": 1}},
    {"key": "attend", "label": "Attend", "name": "Attendance", "unit": "% of days", "better": "higher", "kind": "measured", "in_blend": true, "format": {"style": "percent", "dp": 1}},
    {"key": "survey", "label": "Survey", "name": "Parent survey", "unit": "1 to 5", "better": "higher", "kind": "judged", "judged_by": "rated by parents", "in_blend": true, "format": {"style": "decimal", "dp": 2}}],
  "views": [{"id": "size", "label": "Class size", "metrics": ["size"]}, {"id": "blend", "label": "Blended"}],
  "entities": [{"id": "a", "name": "Elm Elementary", "group": "n", "category": "el", "note": "opened 1998",
                "values": {"pupils": 420, "size": 23.5, "attend": 95.1, "survey": 4.1}}],
  "chips": {"metrics": ["survey"]}, "status_total": {"metric": "pupils", "label": "pupils"},
  "grid": {"title": "Elm Elementary leads on every measure parents feel"},
  "annotations": [{"entity": "a", "metric": "size", "text": "Smallest classes: 23.5 pupils", "detail": "North zone, elementary"}],
  "panels": [{"type": "group-dots", "metric": "survey", "title": "Parent survey by zone", "caption": "North rates highest."},
             {"type": "scatter", "x": "size", "y": "attend", "title": "Class size against attendance", "caption": "..."}]
}
```

What each part drives:
- `metrics`: grid columns, card bars, table columns, legends and the generated caption and how-to text. `better:
  lower` flips the scale and adds a down arrow; `neither` shades the column in a second hue, marks it "not
  ranked" and keeps it out of the blend. `kind: judged` moves the column under the Judged bracket. `in_blend`
  picks the blended metrics; the caption lists them by `phrase`.
- `views`: switcher buttons. One metric sorts by its raw value; several use `combine: "sum"` (same units) or the
  default blend of their 0 to 1 scores; no metrics means the blended score. Default: one view per ranked metric
  plus Blended.
- `groups[].values`: group-level values that are not a mean, such as a ratio of totals. Chips, panels and the
  group table use them; the grid's group average row is always the plain mean of its rows.
- `annotations`: one or two cell notes, drawn under the cell's group with a leader. `panels[].annotate` labels one
  scatter point.
- `series` plus `entities[].series`: the card's line against the middle half of all entities, with numbered
  `events` and shaded `spans`. `{value}` in `series.title` becomes the entity's value of `series.metric`.
- Compute `meta.title`, `grid.title`, panel captions and annotation text in your prep script, and assert them.

## Components and interactions

- `IG.tiles`, `IG.showing`, `ig-chip`, `ig-seg`, `IG.heat.t`, `IG.color.seq`, `IG.color.onFill`,
  `IG.color.gradient`, `IG.tooltip`, `IG.tableView`, `IG.ticks`, `IG.state`, `IG.simNote`, `IG.redraw`.
- Clicking a chip or a group name in the grid or a panel picks that group out (others fade to 18%) and moves the
  card to that group's best row in the current view. Click again, or Clear, to reset.
- Clicking a row, tile, dot or table row opens that entity in the card. Hover any tile for its exact value and
  rank; hover the card's line for each point against the median and middle half.
- The switcher re-sorts groups by their average and rows within each, outlines the columns the view uses, and
  redraws the bar column and legend.

## When the data is thin

- Under about 10 entities: the grid still works but drop the scatter and dot panels; a `comparison` page may read
  better.
- One group: leave out `chips` and group panels; the grid still shows one block.
- No judged metrics: the brackets and card subheads disappear on their own. Keep judged values out of `in_blend`
  if mixing them with measured ones would mislead, and say so in the limits.
- No time series: leave out `series`. No categories: leave out `category` and the category panel.
- Fewer than four panels: the row reflows to the number given; zero panels hides the section.

## Verifying

- `--state "#view=<view id>"`: a view other than the default.
- `--state "#view=<view id>&focus=<group id>&sel=<entity id>"`: a view, a picked-out group and a chosen card.
- `--click '[data-view="<view id>"]'`, `--click '[data-chip="<group id>"]'`, `--click '[data-sid="<entity id>"]'`,
  `--click '#grid-host [data-focus="<group id>"]'`.

Check that column headers fit their columns, annotation text clears the column outline and the grid edge, the
card's bars line up, panel titles do not crowd their captions, and at 420 px the grid scrolls inside its box while
the card stacks below it.

## Known limits

- Column headers are not wrapped: keep `label` to about 8 characters and put the rest in `unit` and `name`.
- Past about 10 metrics or 120 rows the grid gets tall and wide; split the page or facet the groups.
- Colors scale to the best and worst value on the grid, not to any target, and do not rescale when a group is
  picked out (picking out highlights; it does not filter).
- The blended score weights metrics equally. That is a choice; the page says so.
- Ids may not contain `&`, `=` or `#`, because state lives in the URL hash.
- Panels draw in a 300-unit-wide box that scales with its column; a panel draws at most 380 px wide, so one or
  two panels leave white space beside them.
