# Template: comparison

Two groups, before and after: a treatment group that got a change against a control group that did not, over
the same two windows. The page shows the effect with its noise, every outcome at the same size, and what the
change cost.

## When to use it

- One change, applied to some units and not others, with a time series per unit and a before and an after window.
- The question is "did it work, by how much, and at what cost", and both groups share seasonality or drift, so
  the honest effect is the difference in the change, not after against before.

Use a sibling instead when:

- there is no control group, or many series and no single change: **timeseries**
- the reader compares many items across many metrics: **matrix**
- the reader needs to filter and browse individual records: **explorer**
- the finding is best told in a fixed order of steps: **story**; a long written argument: **narrative**

## Sections, in order

1. Sticky bar: segment and kind filters, a Show toggle (treatment, control, both), the theme toggle, and the
   "Showing: ... · Clear" line with group counts.
2. Headline, dek, dummy-data note, byline (source, period and the window dates the page computes).
3. Fact tiles, computed live: one for the primary measure and one per measure. Each has the effect against
   control, a good or bad word, and both groups' raw before and after values. A one-line note gives pooled counts
   and the extra cost per extra unit.
4. Time series: both groups indexed to 100 over the before window, windows shaded, dated events, end labels,
   a gap annotation, crosshair readout; a pinned unit adds its own line.
5. Per-unit effects: one row per unit, treatment first. A dumbbell for the primary (before ring at zero, after
   dot) with control's change as a tick and the unit's noise band around it, then one change bar per measure.
   The biggest gain and biggest drop are annotated.
6. Quadrant scatter: primary lift against one measure's change beyond control, a tab per measure, quadrant
   counts, the noise band, two annotations.
7. Unit chart: treatment units as dots colored by outcome (beat control, within noise, fell short), regrouped
   by segment, kind or outcome with an animated move. Group names filter the page.
8. What we would do next (optional, from `next`), labeled as a judgment.
9. Sortable table of every unit; a row click pins it.
10. Limits, footer.

## Data shape

Full field docs: `templates/comparison.schema.json`. A compact example:

```json
{
  "meta": {"title": "Evening tutoring lifted study hours 27% against comparison schools",
           "dek": "Seven schools added tutoring in January. Seven others are the comparison.",
           "simulated": true, "source": "District attendance logs", "period": "2025 to 2026, monthly",
           "limits": ["Schools were not assigned at random."]},
  "nouns": {"unit": "school", "units": "schools"},
  "groups": {"treatment": {"name": "Tutoring schools", "short": "Tutoring"},
             "control": {"name": "Comparison schools", "short": "Comparison"}},
  "facets": {"segment": {"label": "Area", "all": "All areas"}},
  "labels": {"segment": {"north": "North side", "west": "West side"}},
  "timeline": {"dates": ["2025-01-01", "2025-02-01", "..."], "step": "month",
               "before": [4, 11], "after": [12, 19], "start": 12,
               "events": [{"at": 12, "short": "Tutoring starts", "label": "Evening tutoring starts"}]},
  "primary": {"id": "hours", "name": "Study hours", "noun": "study hours", "per": "a month",
              "more": "more hours", "fewer": "fewer hours"},
  "measures": [
    {"id": "score", "name": "Test score", "kind": "diff", "pool": "mean", "better": "higher",
     "format": "num", "dp": 1, "unit": " pts", "higher": "higher scores", "lower": "lower scores"},
    {"id": "spend", "name": "Spend per hour", "kind": "ratio", "pool": "weighted", "better": "lower",
     "format": "money", "higher": "costlier", "lower": "cheaper", "cost": true}],
  "units": [{"id": "a", "name": "School A", "group": "treatment", "segment": "north",
             "series": [93, 94, "..."], "before": {"hours": 76, "score": 65.8, "spend": 9.65},
             "after": {"hours": 87, "score": 65.2, "spend": 12.19}, "info": [["Pupils", "410"]]}],
  "sections": {"series": {"title": "Tutoring schools pulled ahead in January", "caption": "Monthly hours, indexed."}},
  "next": {"title": "Keep tutoring for a second term before adding schools", "body": ["Why, and the trade-off."]}
}
```

What drives what:

- `primary` is pooled by sum and compared as a ratio: lift = (treatment after / before) / (control after / before) - 1.
- Each `measures[]` entry: `kind: ratio` divides out control's relative change; `diff` subtracts it. `pool:
  weighted` averages by primary volume (per-unit-of-volume measures), `mean` averages across units. `better`
  colors bars and tiles; leave it out when the direction is ambiguous, and set `judged` when it is a judgment.
- One measure with `cost: true` (a cost per primary unit, pooled weighted) adds the extra-cost line to the tiles.
- `series` sets the noise band: the spread of period-to-period changes in the before window, divided by root 2.
- A segment holding only one group's units filters only that side; the other group stays whole.
- `labels.kind` is optional; without it the kind filter and grouping are hidden.

Compute the headline, dek, section headings and `next` in the prep script and assert every claim.

## Interactions and state

`IG.state` keys, mirrored to the hash: `seg`, `kind`, `show` (treatment, control, both), `pick` (unit id),
`x` (measure id on the scatter), `by` (segment, kind, outcome). Hover any mark for exact numbers; click a row,
dot or table row to pin the unit in the side panel (measures table, sparkline with windows, `info`, and "Show
only" buttons). Escape or Close unpins. Each chart has a table view; the main table sorts by any column.

## When the data is thin

- One or two measures: the dumbbell, tiles and scatter shrink to fit. No measures: the scatter hides; consider
  the **timeseries** template instead, since cost is half this page.
- No kind facet: leave out `labels.kind`. No events: leave out `timeline.events`.
- Under about six units per group: the noise band and outcome colors carry little; say so in `meta.limits`, and
  drop `next`.
- No cost measure: the tiles note gives counts only. Say in the limits that cost was not measured.

## Verifying

- `--state "#seg=<segment id>&show=treatment&pick=<unit id>"`: filter, toggle and panel together.
- `--click '#x-tabs button[data-v="<measure id>"]' --click '#by-tabs button[data-v="outcome"]'`: scatter
  switch and the unit regroup.
- `--click '#units-table th[data-k="lift"]'` sorts the table; `th[data-k="m_<measure id>"]` sorts by a measure.
- Check that the tiles match the numbers in the gap annotation and the table, and that end labels are not cut
  off at 420 px.

## Known limits

- Exactly two groups and two windows; no staggered starts and no multiple treatment arms.
- Before and after values per unit come from the data, not from `series`, so keep them consistent in prep.
- The noise band is per period, so it overstates the uncertainty of a window average; the page says "noise",
  not "confidence interval".
- The unit chart shows treatment units only. Past about 120 units the per-unit rows get long; filter first.
- Up to four measures fit the per-unit chart.
