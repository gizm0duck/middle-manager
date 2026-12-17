# Template: timeseries

A page for data whose main axis is time. The reader picks a stretch of periods with a range brush or a preset, and
every tile, line, table and the heat strip follow that range. Files: `templates/timeseries.html`,
`templates/timeseries.schema.json`, worked example in `examples/timeseries/` (`prep.py` shows how to compute the
words and assert them).

## When to use it

- Use it for counts, rates or amounts measured every day, week or month, split a few ways (by region, by type, a
  treatment group against control), where the questions are "when", "how fast" and "which line moved".
- Don't use it for a single before-and-after comparison of a few items: use **comparison**. For many items across
  several metrics with no time axis, use **matrix**. For a list of records to filter and open, use **explorer**.
  For a guided walk through a sequence of findings, use **story**. For a written argument with a few charts, use
  **narrative**.
- It needs at least about 12 periods. With fewer, a slope chart or dumbbell in **comparison** reads better.

## Sections, in order

1. Sticky bar: "Lines by" grouping selector, measure switcher, Number / Index / % change, rolling average,
   theme. The second row is the "Showing: ... · Clear" line.
2. Header: headline, dek, dummy-data note, byline (source and period).
3. Fact tiles, computed live for the range: highest period (with a second peak if there is one), lowest period,
   total in the range, change across the range. A note says what they count and over which lines.
4. Main chart: range presets, legend (click to hide a line, hover to highlight), line chart with events, shaded
   bands, end labels, chart notes and a crosshair, the brush strip under it, a note on the values, and the table
   view.
5. What changed: a sortable table with start, end, change bar, highest period and a sparkline per line. Its heading
   is written by the page from the range ("Every region grew from ...; North grew most (+12%) ...").
6. Heat strip: one row per line, one column per period, one sequential hue; each row on its own scale or one
   scale for the grid. The outlined block is the range. Table view.
7. Limits: the data's first limit, then the template's method notes (start and end windows, % change, rolling
   average, second-peak rule), then the rest of `meta.limits`. Footer.

Clicking a line, a legend name, a table row or a heat row label pins that series and opens a side panel with its
totals and, when `members` is given, the members inside it with their own totals, change and trend.

## Data shape

```json
{
  "meta": {"title": "Online orders doubled after the spring sale and held", "dek": "Two to four sentences.",
           "simulated": true, "source": "Order system export", "period": "Jan 2025 to Dec 2025",
           "limits": ["Dummy data for layout review. Not real.", "Returns are not subtracted."]},
  "time": {"unit": "week", "periods": ["2025-01-06", "2025-01-13", "..."], "rolling": 4},
  "measures": [
    {"id": "orders", "noun": "orders", "unit": "orders a week", "dp": 0, "sum": true, "high": "Busiest", "low": "Quietest"},
    {"id": "aov", "noun": "average order value", "unit": "dollars per order", "dp": 2, "sum": false,
     "note": "Average order value divides revenue by orders that week."}
  ],
  "groupings": [
    {"id": "region", "singular": "region", "plural": "regions",
     "series": [{"id": "north", "sub": "4 stores", "members": ["s1", "s2"], "values": {"orders": [], "aov": []}}],
     "notes": [{"series": "north", "date": "2025-04-07", "pos": "above", "text": ["Spring sale", "+80% in a week"]}]}
  ],
  "members": {"singular": "store", "plural": "stores",
              "items": [{"id": "s1", "attrs": {"region": "North"}, "note": "opened 2025", "values": []}]},
  "events": [{"date": "2025-04-07", "short": "Sale", "label": "Spring sale starts, 20% off everything"}],
  "bands": [{"from": "2025-07-07", "to": "2025-07-28", "label": "Warehouse move"}],
  "presets": [{"id": "h1", "label": "First half", "from": "2025-01-06", "to": "2025-06-30"}],
  "sections": {"main": {"title": "North led every week"}, "heat": {"title": "Every region peaks in December"}},
  "labels": {"grouping": {"region": "Region"}, "measure": {"orders": "Orders", "aov": "Average order value"},
             "region": {"north": "North"}, "member": {"s1": "Harbor Street store"}}
}
```

What each field drives:

- `time.unit` sets every date label and the words on the page ("week of", "a day", "months"), the default rolling
  window (7, 4 or 3) and the start and end windows. `time.periods` are evenly spaced ISO dates; every values array
  has one entry per period (nulls allowed). Events, bands, notes and presets refer to these exact strings.
- `measures`: the first is the default line measure. The first one with `sum` not false is the **tile measure**:
  tiles, the brush overview and the panel totals add it up over the lines in view, so give each grouping's series
  values that together make the whole. `high` and `low` replace "Highest" and "Lowest".
- `groupings`: each becomes an option in "Lines by"; up to 8 series each, colored by their order, never by rank.
  `notes` are drawn only for that grouping, placed clear of the lines or numbered under the chart.
- `presets` become range buttons; without them the page offers all periods and the last 30 days, 13 weeks or 12
  months.
- `sections` hold the two fixed headings; write them as takeaways and assert them in your prep script. The "what
  changed" heading is computed by the page.
- Labels: every series, grouping, measure and member name comes from `labels`, never from ids.

## Writing the words

Compute the headline, dek, headings and note text in a prep script and assert each claim, as
`examples/timeseries/prep.py` does. The default view is the full range, so the tiles on load show the full-range
numbers: if the headline says "almost double", check it against the same highest and lowest periods the tiles show.

## When the data is thin

- One measure: the measure switcher hides itself. One grouping: the "Lines by" selector hides.
- No members: the panel shows totals only. No events or bands: their legend keys disappear.
- One series in a grouping (a "whole" line) works; the change heading then names that series.
- Under about 12 periods, use **comparison** instead; the brush and presets have nothing to pick from.
- Keep chart notes to one or two per grouping; skip them where nothing stands out.

## Verify

`shoot.py` reads the hash state (keys from `IG.state`):

- `--state "#mode=pct&roll=1"`: % change from the previous period with the rolling average.
- `--state "#g=<grouping id>&mode=index&m=<measure id>"`: another grouping and measure as an index.
- `--state "#range=10,30&pin=<series id>"`: a custom range with the panel open.
- `--state "#heat=grid"`: one scale for the heat strip.
- `--click '#presets button[data-id="<preset id>"]'` then `--click '#change-table tbody tr'`: a preset, then pin the
  top row of the change table.
- `--click '#legend button.ig-key'`: hide the first series.

Check that end labels don't overlap, chart notes sit clear of lines (or appear as a numbered list under the chart),
the tiles match the headline on load, and the panel and change table show no "n/a" where data exists.

## Known limits

- % change means change from the previous period, so it is noisy for small series and starts one period late; with
  the rolling average on, the faded single-period lines can set the y scale.
- Index and the change table use the average of the first and last few periods of the range, not the single end
  points.
- Event labels are short; long `short` text stacks into more rows above the chart.
- The rolling average is centered, so it reaches past the edges of the range.
- Notes are anchored to a period and series; their text is fixed, so phrase them as facts that stay true in every
  display mode.
- The heat strip draws one rectangle per period per series; past about 400 periods the cells get thinner than a pixel.
