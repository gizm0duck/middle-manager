# Template: explorer

An explorable page for many records (hundreds to a few thousand), each with one outcome level, several categorical
attributes and one number. It answers "who or what drives this outcome?" Every filter, tile and mark is linked:
clicking one updates every count, panel, chart and row on the page.

## When to use it, and when not to

Use it when:
- each record lands in one of 2 to 6 ordered outcome levels (kept, lapsed, churned; passed, retried, failed)
- each record has 2 to 9 categorical facets with a handful of values each
- the reader wants to find which facets sort records into outcomes, then read individual records

Use a sibling instead when:
- a few items are compared across many metrics: `matrix` (heat grid) or `comparison`
- the question is change over time: `timeseries`
- a treatment against a control, or a before and after: `comparison`
- the reader should be walked through a fixed argument: `story` (scroll steps) or `narrative`

## Sections, in order

1. Dummy-data note and theme toggle, then the headline, dek and byline (source, period).
2. Outcome tiles: one per level, with its live share, count and rule. Clicking a tile selects that outcome.
3. Segmented outcome bar with an optional caption that adds up the top and bottom levels.
4. Filter chips: one row per facet, with live counts. Any value within a row, every row must match.
5. Sticky status line: "N in view. Showing: ... · Clear".
6. Ranked outcome bars: one small panel per facet. Each value gets a stacked outcome bar, its count, and the
   share in the selected outcome with a 95% margin of error. Panels are labeled by their association with the
   outcome (Cramér's V), ranked live. Each panel ignores its own filter row and fades the values filtered out.
7. Dot plot (optional): the measure's median and middle half for every pair of two facets, with a count column
   and a share-in-outcome column. One annotation marks the group with the widest gap between its first and last
   row.
8. Record list: every record in view, sortable on any column, 50 at a time.
9. Record reader: a side panel with the full record and how its peer group fared.
10. Limits, then the footer.

## Data shape

Full schema: `templates/explorer.schema.json`. A compact example on a made-up topic:

```json
{
  "meta": {"title": "Large stores grew 3 times as often as small ones", "dek": "Every store in the chain, by how sales changed in 2025. Click a tile or chip to filter.",
           "simulated": true, "source": "Store ledger", "period": "2025", "limits": ["Sales trend compares 2025 with 2024."]},
  "noun": {"one": "store", "many": "stores"},
  "outcome": {"name": "Sales trend", "levels": [
      {"id": "grew", "name": "Grew", "desc": "Up more than 5%."},
      {"id": "flat", "name": "Held flat", "desc": "Within 5%."},
      {"id": "shrank", "name": "Shrank", "desc": "Down more than 5%."}],
    "summary": {"high": {"levels": ["grew"], "phrase": "grew"}, "low": {"levels": ["shrank"], "phrase": "shrank"}}},
  "facets": [
    {"id": "region", "name": "Region", "title": "By region", "values": ["north", "coast"], "notes": {"coast": "opened in 2025"}},
    {"id": "format", "name": "Store format", "title": "By format", "values": ["small", "large"]}],
  "measure": {"key": "sales", "name": "Sales index", "axis": "Sales index, 2024 = 100", "dp": 1},
  "fields": [{"key": "staff", "name": "Staff", "kind": "number"}],
  "sections": {"panels": {"title": "Format sorts stores far more than region does"},
               "dots": {"title": "Large stores sit higher in every region", "group": "region", "split": "format",
                        "note": "{group}: median {a} for small stores, {b} for large"}},
  "reader": {"peers": ["region", "format"]},
  "labels": {"region": {"north": "North", "coast": "Coast"}, "format": {"small": "Small", "large": "Large"}},
  "records": [{"id": "s1", "name": "Store 1", "outcome": "grew", "region": "north", "format": "large", "sales": 131.5, "staff": 22}]
}
```

What each part drives:
- `outcome.levels`: tiles, bar segments, legends, list column and reader. Colors use `slot` (house categorical
  slot 1 to 8), defaulting to the level's position; keep one slot per level.
- `facets`: chip rows, panels, list columns and reader rows. Value names come from `labels[facet id]`.
  `column` is a short list header, `shortValues` names rows in the dot plot at narrow widths, and `notes` adds a
  muted note beside a group name.
- `measure`: dot plot axis, the list's bar column (default sort) and the reader's peer median.
- `fields`: extra record attributes for the list and reader only; they are not analyzed. Put judged values, such
  as ratings, here and say in `name` who judged them.
- `sections.panels.title` and `sections.dots.title`: takeaway headings, computed in your prep script.
- `meta.limits`: your caveats. The template adds the dummy-data line and its own notes on the association score
  and margins of error.

There are no `meta.tiles`: the outcome tiles are the fact tiles, computed live from the records. Put the one
number the headline needs on a tile or panel (a level share, a facet value's share).

## Components and interactions

- `IG.tiles` (clickable), `IG.showing`, `ig-chips` with live counts, `IG.tooltip`, `IG.hit`, `IG.tableView`,
  `IG.panel`, `IG.simNote`, `IG.state`, house table and inline-bar classes.
- Clicking a tile, bar segment or panel segment selects that outcome (click again to clear). Bold shares, the dot
  plot's right column, the list and every chip count follow it.
- Clicking a chip or a panel row label toggles that filter. Clicking a dot plot row filters to that pair.
- Clicking a list row opens the reader; Escape or Close shuts it. Clicking a header sorts.
- Every panel and the dot plot have a "Show these numbers as a table" disclosure.

## When the data is thin

- Fewer than about 200 records: margins of error get wide. Keep the panels but say so in the limits, and raise
  `sections.dots.minGroup` or leave `dots` out.
- Only two facets: use both as `dots.group` and `dots.split`, or leave the dot plot out.
- No numeric measure worth plotting: still give a count-like measure for the list, and leave `dots` out.
- More than 6 outcome levels: fold them into 6 or fewer before shaping the data.
- Two outcome levels: the page still works; drop `outcome.summary`.

## Verifying

- `--state "#sel=<level id>"`: one outcome selected.
- `--state "#f-<facet id>=<value>,<value>&sel=<level id>"`: filters and an outcome together.
- `--state "#open=<record id>"`: the reader open.
- `--state "#sort=f-<facet id>&dir=1"`: list sorted by a facet.
- `--click ".ig-tile:nth-child(2)"`, `--click '.ig-chip[data-f="<facet id>"][data-v="<value>"]'`,
  `--click "#list tbody tr:first-child"`, `--click "#sec-dots .ig-hit"`, `--click ".x-more"`.

Check that tiles line up at the top, panel subtitles do not crowd the bars, the dot plot annotation sits clear of
group names, and at 420 px the list scrolls inside its box.

## Known limits

- Ids may not contain commas, ampersands, equals signs or hashes, because filters live in the URL hash.
- The list renders 50 rows at a time; very large files (over about 5,000 records) slow every click.
- Panels are built for short value names; long names are cut with an ellipsis (the full name is in the tooltip
  and table).
- The association score and margins of error describe association in the records shown, not cause.
- The dot plot annotation compares the first and last rows of `dots.split`, so order those values so the
  comparison means something.
