# Representing the data

If the `dataviz` skill is available, read it before choosing chart forms or colors; it covers marks, color jobs
and the palette validator in more depth. This file covers the decisions specific to infographic pages.

## Find the story first

Before picking a template, answer these from the data:

1. What is the one comparison the reader should leave with? It becomes the headline.
2. What are the two or three angles a curious reader would drill into next? They become the linked views.
3. Which metrics are outcomes (quality, ratings, correctness) and which are costs (money, time, volume, effort)?
   Both get equal space.
4. What is measured and what is judged?
5. Where is the noise? Repeat runs, small samples and seasonal swings all need a band or a caveat.

If a claim isn't supported by the data, don't headline it. Compute every number in the build script or the page's
JS from the data itself, never by hand.

## Choose the form by the job

| Job | Form |
|---|---|
| One headline number | A fact tile, not a chart |
| Compare a few items on one measure | Horizontal bars, sorted, zero baseline |
| Compare many items on one measure, narrow range | Dot plot |
| Many items across several measures | Heat grid with a metric switcher |
| Two measures per item (cost against quality) | Scatter with quadrant notes, one axis per measure |
| Change between two points | Slope chart or dumbbell |
| Change over time, few series | Line chart, direct end labels |
| Change over time, many series | Small multiples on a shared y scale, or a heat strip (time by series) |
| Composition | A single stacked bar or a 100% bar; avoid pies over four slices |
| Distribution | Histogram, strip plot or box summary with the points |
| Treatment against control | Effect bars with intervals, plus both groups' raw lines |
| Flow from one state to the next | Ranked outcome bars or a simple funnel; no sankeys under 3 stages |

## Color by job

- **Identity (categorical):** a fixed order of hues assigned to entities, never by rank. Up to 6 or 8 series;
  beyond that fold into "Other", facet, or let the reader pick. Validate with `scripts/validate_palette.js` in light
  and dark.
- **Magnitude (sequential):** one hue, light to dark. Good-to-bad grids put the deepest step on the best observed
  value. Flip lower-is-better metrics so deep still means best.
- **Polarity (diverging):** two hues with a neutral gray midpoint, for above or below a target or zero.
- **Status:** good, warning and bad colors are reserved for status and always come with a word or icon.
- Text is always in text colors, never the series color.

## Normalizing and blending

- For a blended score, scale each metric to 0 to 1 across the items shown (best = 1, flipping lower-is-better
  metrics), then average. Say which metrics are in the blend, and leave out ones where better or worse is
  ambiguous.
- Rescale when filters change what's in view, and say in the legend that the scale runs from the worst to the best
  item shown.
- Index time series to 100 at the start of the selected range when series differ in size and the question is about
  growth.

## Uncertainty and comparison

- Repeat runs: show the spread (range ticks, band) next to the mean.
- Treatment against control: show the difference in the change, not after against before alone, when both groups
  share seasonality or drift.
- Small groups: show the count next to the rate, and fade or flag groups under a stated minimum.

## Shaping the data for a template

Each template reads one JSON object. Its fields are documented in `templates.md` and in a comment at the top of
the template file. The build script checks the object against that shape before inlining it. Keep a `labels` map
(id to plain name) for every category, and a `meta` block with title, dek, source, period and `simulated: true|false`.
