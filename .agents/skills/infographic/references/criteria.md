# Criteria every page meets

An infographic page is dense, calm and explorable: the reader can move around it, dig into any number that matters
and see the same data from several angles. It is not a written report with charts dropped in, and it is not a
slide deck.

Use this as the checklist. Every item applies to every template unless the template's section in `templates.md`
says otherwise.

## The page

- **An infographic, not a story.** The page is explored, not scrolled through in a fixed order. Scroll-driven steps
  (a pinned chart with text cards that change it) belong only to the **story** template.
- **Drill down from different angles.** Views are linked: picking a segment, filter or item anywhere filters or
  highlights every other view on the page. Clicking a mark opens its full record in a side panel or pinned detail.
  Hovering shows exact numbers.
- **The headline states the takeaway** as a declarative sentence with real numbers: "Riders who live near a
  station ride three times as often", not "Ridership overview". Aim for one clause. Two clauses is the ceiling.
- **A short dek, not a wall of text.** Two to four short sentences under the headline. Move numbers out of prose
  and into fact tiles.
- **Fact tiles** sit right under the dek: three to six big numbers, each with a one-line label saying what it is
  and what it is compared against ("3.1x as many trips as riders 1 km or more away").
- **Section headings are takeaways too**, in sentence case.

## Names and tables

- **Descriptive names everywhere.** Never show internal codes, variable names, IDs or abbreviations as labels.
  Every group, series, metric and filter gets a plain-language name. If a code must appear, the plain name comes
  first and the code follows in muted text.
- **Readable tables.** Short headers. Numbers right-aligned in tabular numerals. No cell wraps to three lines.
  Deltas sit muted next to the value. When comparing a few groups across many metrics, put metrics in rows and
  groups in columns, or give each group its own small panel. Prefer an inline bar in a cell over a bare number
  column.

## Weight and honesty

- **Every dimension that matters gets equal weight.** When there is a quality or outcome metric alongside cost,
  time or volume, show them side by side at the same size. Never bury cost in a footnote or a tooltip.
- **Separate measured from judged.** Counts, durations and money are measured. Ratings, grades and model or human
  judgments are judged. Label judgments as judgments and keep them in visually distinct places.
- **Show noise and uncertainty** wherever it exists: a shaded band, range ticks or an interval. A caption says what
  the band is ("shaded band: range across 5 repeat runs").
- **Plot the data you have.** If any of it is simulated, a visible note near the top and in the footer says so
  ("Dummy data for layout review. Not real.").

## Color and annotation

- **Good-to-bad grids use one sequential hue**: the deepest step for the best value observed, the lightest for the
  worst, scaled to the min and max actually on the grid. A metric switcher changes what the grid is colored by.
  For lower-is-better metrics the scale flips so the deep end still means best. A "blended" option averages the
  normalized metrics on a 0 to 1 scale and says which metrics it includes.
- **Annotate on the chart.** Write a short note next to the notable mark with a thin leader line. One or two per
  chart: the ones that carry the takeaway.

## State and access

- **Filter state is always visible**: a "Showing: X · Clear" line or chips, plus counts that update
  ("1,430 of 1,800 riders in view").
- **Every major chart has a data view**: a "Show these numbers as a table" disclosure under it.
- **Light and dark** both work, following the system setting, with a manual toggle (auto, light, dark).
- **It works at 420 px wide**: panels stack, tables scroll sideways inside their own box, and nothing clips.
