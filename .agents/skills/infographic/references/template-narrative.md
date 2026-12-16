# Template: narrative

One argument in ordered sections. Each section has a takeaway heading, one to three short paragraphs and one or two
interactive charts. The page reads top to bottom, but nothing is scroll-driven: every chart is live from the start,
and two page-wide filters (a colored **group** and a plain **category**) narrow every chart at once. Any item opens
its full record in a side panel.

## When to use it

- You have one set of items (stores, teams, schools, services) that each belong to one group and one category, with
  a headline measure per item, and you want to walk the reader through four or five findings about them in order.
- The findings need different chart forms: a share of the total, a per-item grid, a trend with dated events, a
  before and after comparison, profiles by category, a ranked table.

When not to:

- The reader should step through a fixed sequence with a pinned chart: use **story** (the only scroll-driven one).
- The reader should explore one big dataset freely from many filters: use **explorer**.
- Many items across several metrics, colored good to bad: use **matrix**.
- A few options compared side by side on quality and cost: use **comparison**.
- Several series over time are the whole point: use **timeseries**.

## Page sections, in order

1. Sticky bar: "N of M items, X in view (P%). Showing: ... · Clear", plus the theme toggle.
2. Headline, dek, byline (source, period, dummy-data note), then 3 to 6 fact tiles.
3. `sections[]`, in data order. Each: optional kicker, heading, paragraphs, the chart, and optionally `second`
   (more paragraphs and a second chart).
4. "How this was made" (from `meta.method`, hidden when empty) and "Limits".
5. Footer with the source and the dummy-data note.

## Data shape

Full field docs are in `templates/narrative.schema.json`. A compact example:

```json
{
  "meta": {"title": "Two regions take 60% of orders, and late hours lifted the valley 21%",
           "dek": "Eighteen stores across three regions in 2025. Late hours started in the valley in July.",
           "simulated": false, "source": "Store ledgers", "period": "2025",
           "tiles": [{"value": "126,527", "label": "Orders in 2025", "detail": "Across all 18 stores"}],
           "method": ["Orders are counted at the store that took them."], "limits": ["Hours were not randomized."]},
  "names": {"item": "store", "items": "stores", "group": "region", "groups": "regions",
            "category": "store format", "categories": "store formats", "measure": "orders"},
  "labels": {"group": {"north": "North coast", "valley": "Central valley"}, "category": {"express": "Express"}},
  "groupInfo": {"valley": {"detail": "Inland", "tag": "late hours"}},
  "measure": {"label": "Orders", "format": "int"},
  "series": {"label": "Orders each month", "step": "month", "dates": ["2025-01-01", "2025-02-01"],
             "events": [{"index": 6, "short": "Late hours", "label": "Valley stores open until midnight"}],
             "windows": [{"from": 0, "to": 5, "label": "First half"}, {"from": 6, "to": 11, "label": "Second half"}]},
  "items": [{"id": "x1", "name": "Elm Road", "group": "north", "category": "express", "value": 6417,
             "series": [520, 540], "flags": {"loyalty": true}, "metrics": {"basket": 46.85, "score": 3.3},
             "compare": {"basket": [44.1, 46.85]}, "detail": "9 checkouts"}],
  "record": {"fields": [{"key": "basket", "label": "Average basket", "format": "money2"},
                        {"key": "score", "label": "Shopper score, 1 to 5", "format": "dec1", "judged": true}]},
  "sections": [{"kicker": "Question 1 · Where do orders come from?", "heading": "Two regions take 60% of orders",
                "text": ["North coast and the valley ..."], "kind": "share",
                "chart": {"title": "Every order in 2025, by region", "caption": "Click a region to filter the page."}}]
}
```

What drives what:

- `labels.group` order fixes each group's color slot (at most 8). Put them in the order you want the palette read;
  filters never repaint them. `labels.category` order is the panel and grid order.
- `items[].value` is summed by the share chart, the counts in the bar, waffle sorting, ranks and the record.
- `items[].series` (one number per `series.dates`) feeds the line, change and record sparkline.
- `names` supply every noun in counts and buttons ("12 of 60 stores", "All regions").
- Formats: `int`, `dec1`, `dec2`, `pct`, `pct1` (fractions), `money`, `money2`, `compact`.
- Paragraph text may bold one phrase with `**double asterisks**`. Compute every number in your prep script.

## Section kinds and their options

| kind | Draws | Interactions | `chart` options |
|---|---|---|---|
| `share` | One bar split by group with direct labels; a list of the picked group's items | Click a segment or label to filter by group; click an item for its record | `title`, `caption` |
| `waffle` | One square per item, grouped by category, sorted by value; filled by a yes or no flag | Mode chips switch the flag; click a category name to filter; square opens the record | `modes: [{flag, label, yes, no}]` |
| `line` | Sum of `series` for items in view, events with leaders, window brackets | Group chips; crosshair tooltip with share of all and step change | `title` (the filter name is appended), `caption` |
| `change` | Change between two windows: summary rows for `sets`, then one bar per group | Click a group row to filter | `before`, `after` (default `series.windows`), `sets: [{name, groups}]` |
| `multiples` | One small profile per category on a shared scale, peak labeled | Hover syncs a readout across panels; click a panel to filter by category | `profiles`, `x`, `xTitle`, `ticks`, `format` |
| `ranked` | Sortable table of items in view, inline bars, muted deltas, judged columns flagged | Click a header to sort; row opens the record; top N with "Show all" | `columns: [{key, label, format, bar, judged, delta}]`, `top` |

Every kind except `ranked` gets a "Show these numbers as a table" disclosure. The record panel shows a sparkline,
a Measured block, a Judged block (fields with `judged: true`) and an optional before and after table
(`record.compare` with `items[].compare` pairs).

## When the data is thin

- No time series: drop `series`, and skip the `line` and `change` kinds; the record omits the sparkline.
- No categories: leave out `labels.category` and `items[].category`, and skip `waffle` and `multiples`.
- No before and after: skip `change` and `record.compare`.
- Fewer findings: three sections is fine. Don't pad with a chart that repeats a tile.
- Few items (under about 12): prefer `share` and `ranked`; the waffle reads as noise.

## Verifying

- States (`--state`): `#group=<id>`, `#cat=<id>`, `#mode=<flag>`, `#sort=<column key>&dir=1`, `#all=1`,
  `#pick=<item id>` (opens the panel). Combine with `&`.
- Clicks (`--click`): `.nv-pbar .nv-s:nth-child(2)` (pick a group), `.nv-tabs .ig-chip:nth-child(2)` (waffle mode),
  `.nv-mp:nth-child(1)` (category from the multiples), `.nv-rank th:nth-child(6) button` (sort),
  `.nv-more` (show all rows), `.nv-sq` (open a record).
- Check that the line title names the filter, the share list appears when a group is picked, the change rows dim,
  and no "Show all" button shows when the rows fit.
- errors.txt also reports a chart host missing its table view, or an unknown `kind`.

## Known limits

- Sections and their `data-ig` markers are built at runtime, so `check.py` sees no chart or table-view elements in
  the static file; the page checks the pairing itself and reports to errors.txt.
- The waffle and multiples kinds share one `mode` and one category filter; two waffles on one page share the mode.
- Profiles in `multiples` are given per category and do not react to the group filter.
- Group colors stop at 8 groups; more fall back to the neutral gray.
- The share bar labels hide below 640 px and a list takes their place.
