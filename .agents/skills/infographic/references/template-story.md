# Story template

`templates/story.html` with `templates/story.schema.json`. Example: `examples/story/` (`prep.py`, `data.json`;
build it to see the page).

## When to use it

Use it when the data has a sequence of findings about the same set of items (stations, stores, schools, teams) and
the reader should see each finding on one chart that changes: re-sorted, recolored, annotated, with items faded in
or out. It is the only template with scroll-driven steps. Typical fit: 20 to 80 items, three to eight steps, each
step one measure per item.

Don't use it when:
- there is no order to the findings, or one view answers the question: use `explorer`
- the story is change over time for a few series: use `timeseries`
- a few groups are compared across many metrics: use `matrix` or `comparison`
- the reader needs prose with charts in between and no pinned chart: use `narrative`

## Sections, in order

1. Headline, dek, byline (source and period), dummy-data note, theme toggle.
2. Fact tiles (three to six).
3. Intro paragraphs (`story.intro`).
4. The steps: a pinned dot plot (one row per item, a stem from zero to the dot) beside numbered cards. Step
   buttons, Previous and Next, arrow keys, and `#step-N` links. With reduced motion (or `?static`), every step
   becomes its own static chart next to its card.
5. "Show these numbers as a table": every item with every step's measure.
6. Sticky filter bar: "N of M items in view. Showing: ... · Clear" and one chip per group.
7. Trend (optional): small multiples, one panel per group, the sum of its items' series, with numbered events,
   a shaded span, a synced hover readout, a same-scale or own-scale switch. Clicking a panel filters by group.
8. Scatter (optional): two measures, dot size by a third, rings for a tagged set, medians, a switch between
   horizontal measures, one or two notes per view.
9. Reader (optional): a sortable list and the open record: fact columns, the item's own line, a table of where it
   stood at each step (value, rank, "Show" jumps to that step), and an optional two-column compare table.
10. How this was made (`meta.method`), Limits (`meta.limits`), footer.

## Data shape

```json
{
  "meta": {"title": "Stores with a loyalty desk ended the year 18% above spring", "dek": "...", "simulated": true,
           "source": "Store ledger", "period": "2026", "tiles": [{"value": "+18%", "label": "...", "detail": "..."}],
           "method": ["..."], "limits": ["..."]},
  "labels": {"group": {"n": "North", "s": "South"}, "category": {"big": "Large store"}},
  "noun": {"one": "store", "many": "stores"}, "groupNoun": "regions", "groupNotes": {"n": "Urban"},
  "roles": {"desk": {"label": "Loyalty desk stores", "color": 1}, "other": {"label": "Other stores", "color": "neutral"}},
  "identity": {"paint": [{"match": {"by": "tag", "in": ["desk"]}, "role": "desk"}], "rest": "other"},
  "total": "sales",
  "measures": {"sales": {"label": "Sales", "axis": "sales in the year", "format": "money", "dp": 0},
               "chg": {"label": "Spring to fall", "axis": "change in weekly sales", "format": "change"}},
  "items": [{"id": "st1", "name": "Elm Road", "group": "n", "category": "big", "tags": ["desk"],
             "values": {"sales": 120000, "chg": 0.18}, "series": [2100, 2300]}],
  "story": {"intro": ["Each row is a store. [[desk|Loyalty desk stores]] are in blue."],
    "steps": [{"title": "The desk stores pull ahead", "text": ["..."], "head": "Change in weekly sales",
               "sub": "Desk stores in blue.", "measure": "chg",
               "paint": [{"match": {"by": "tag", "in": ["desk"]}, "role": "desk"}], "rest": "other",
               "refs": [{"value": 0.18, "label": "desk stores together +18%", "role": "desk"}],
               "notes": [{"item": "st1", "text": "Elm Road: +31%, the most"}]}]},
  "trend": {"title": "Weekly sales by region", "periods": ["2026-01-05", "2026-01-12"], "unit": "dollars"},
  "scatter": {"y": "rating", "x": [{"measure": "sales"}]},
  "reader": {"sort": ["sales"], "facts": [{"title": "Money", "rows": ["sales"]}]}
}
```

What each part drives:
- `measures` formats every number: `count` and `money` start the dot plot at zero; `change` is a signed fraction
  with a zero line; `share` prints a percent; `judged: true` labels the axis as judged; `better` sets rank order.
- A step's `measure` places the dots; `sort` and `order` order the rows (default: the measure, largest on top).
- `highlight` bolds matching labels and grays the rest; `paint` and `rest` color by role; `fade` removes items
  from the layout for that step (they fade out and back in). Items with a null measure keep a dim label at the
  bottom, and `missing` says why.
- `groupBy` puts rows under group headers ordered by `values`, with a solid tick per group and `notes` after the
  header name. `refs` draw dashed lines with labels, `band` a tinted span, `notes` one or two leader-line notes
  on an item or at an x value.
- Card and intro text accept `**bold**` and `[[role|text]]`, which prints the role's swatch before bold text, so
  the words carry the same colors as the chart.
- `roles[*].color` is a categorical slot 1 to 8, or `ink`, `neutral`, `ghost` (these three exist without an entry).
- `identity` colors the scatter, reader bars and the item's own line. `trend.paint` colors panels by group.

Compute every value in your prep script, including group values, reference lines and note text, and assert each
claim in the headline, tiles and cards there. See `examples/story/prep.py`.

## Components and interactions

`IG.steps` (buttons, arrow keys, `#step-N`, reduced motion), `IG.tiles`, `IG.showing`, `IG.state` (keys
`group`, `pick`, `scale`, `x`, `sort`, mirrored to the hash), `IG.tooltip`, `IG.tableView`, `IG.simNote`. Clicking
any dot, list row or table row opens that item in the reader and rings it in every chart.

## When the data is thin

- Fewer than three steps: use `explorer` instead.
- No time series: leave out `trend`. No second measure worth plotting: leave out `scatter`. Few fields per item:
  leave out `reader.facts` and `reader.compare`; the step table still works.
- Fewer than 15 items: rows get tall and sparse; consider a smaller `.ig-sbox` height or a different template.
- No groups that matter: give every item one group and skip `groupBy`; the filter bar then has one chip.

## Verifying

```
python3 scripts/shoot.py page.html --out shots/
python3 scripts/shoot.py page.html --state "?static" --out shots-static/      # every step as its own chart
python3 scripts/shoot.py page.html --state "#step-5" --out shots-step5/
python3 scripts/shoot.py page.html --click ".ig-stepnav .ig-step-n[data-i='3']" --out shots-btn/
python3 scripts/shoot.py page.html --click ".ig-chip:nth-child(2)" --click "#scale-seg button[data-v=own]" --out shots-filter/
python3 scripts/shoot.py page.html --state "#x=<measure>&pick=<item id>&sort=<measure>" --out shots-reader/
```

The default full-page shot shows only the step that is active at the window's middle, with long gaps between
cards. Read the `?static` shots to check every step's chart, notes and labels.

## Known limits

- Scroll timing, smooth scrolling and the sticky figure can't be checked from screenshots.
- Row labels are sized to fit the figure height; past about 90 items they get too small to read.
- Notes are placed by simple rules, not collision search. Keep them short and check them in the static shots.
- The trend panels sum item series per group; they can't show rates or averages.
- The reader's compare table shows the difference of two measures in the right measure's format.
