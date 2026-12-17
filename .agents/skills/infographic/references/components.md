# Components and the IG library

Every template is built from the same components. Styles are `ig-` classes in `assets/house.css`; behavior is in
`assets/charts.js`, exposed as `window.IG`. The full API, one line per function, is in the comment at the top of
`charts.js`. Read it before writing template code, and add to a template only what the library doesn't do.

## Page frame

| Component | How it looks and behaves | IG |
|---|---|---|
| Control bar | Sticky row at the top: filters, metric or display switches, theme toggle, the "Showing" line | `IG.state`, `IG.showing`, `IG.theme` |
| Header | Serif headline, a short dek, the dummy-data note when simulated | `IG.simNote(meta)` fills `[data-ig="simulated-note"]` |
| Fact tiles | Three to six big numbers, each with a label and a comparison line. Tiles can act as filters | `IG.tiles(el, tiles, {onClick, selected})`, tiles `{id, value, label, note}` |
| Section | A takeaway heading, a one-line caption on how to read the chart, the chart, its table view | `data-ig="chart"` wrapper |
| Limits and footer | "How this was made" or "Limits" list, source, period, dummy-data note again | |

## Filters and state

- **One store.** `IG.state.init(defaults, {hash: true})` holds every piece of UI state that more than one view
  reads: filters, selected item, metric, range, display mode. Views subscribe and re-render. Keeping state here
  means it survives theme changes, can be linked to, and can be forced by `shoot.py --state`.
- **Visible state.** `IG.showing(el, parts, onClear, {count})` renders "Showing: all 6 regions, weeks 1 to 52 ·
  Clear" with a count ("1,430 of 1,800 in view"). Show it near the controls.
- **Controls.** Use a select for more than five options, segmented buttons (`ig-seg`) for two to five exclusive
  options, chips (`ig-chip`) for multi-select, and a checkbox for a single on or off option such as a rolling
  average. All have visible focus and work from the keyboard.
- **Linked views.** Picking a segment, bar, tile, cell or line anywhere sets state; every other view highlights or
  filters to match. Clicking a mark opens its record in the panel.

## Charts

| Component | Notes | IG |
|---|---|---|
| Scales and axes | Linear, band and time scales; recessive gridlines; axis titles with units | `IG.scale.*`, `IG.axis.left/bottom` |
| Tooltip | One shared tooltip, kept on screen, exact numbers, hit targets bigger than the mark | `IG.tooltip`, `IG.hit` |
| Crosshair | On line charts: a vertical rule and every visible series' value at that x | `IG.crosshair` |
| Annotation | A short note with a thin leader line. If there's no room it becomes a numbered marker and the note moves under the chart | `IG.annotate` |
| End labels | Line names at the right end, nudged apart, with leaders; dropped when lines bunch, and the legend carries identity | `IG.endLabels` |
| Legend | Always for two or more series, also toggles series; plus direct labels for up to four | `ig-legend` |
| Noise band | Shaded `--ig-band` area or range ticks, with a caption naming it | |
| Heat grid | Sequential green-to-white cells, scaled to the min and max on the grid, flipped for lower-is-better, optional 0 to 1 blend | `IG.heat.cell`, `IG.heat.t`, `IG.heat.blend`, `IG.heat.legend`, `IG.normalize` |
| Sparkline | Tiny trend line in a table cell or panel | `IG.sparkline` |
| Range brush | A strip under a time chart: drag to choose, drag to move, handles, arrow keys, presets | `IG.brush` |

## Tables and the record reader

- **Sortable table.** `IG.table(el, {columns, rows, sort})`: short headers, right-aligned tabular numbers, muted
  deltas, inline bars, sparklines. Clicking a row can set state.
- **Table view.** `IG.tableView(details, columns, rows)` fills the "Show these numbers as a table" disclosure
  under each major chart and marks it `data-ig="table-view"`. It shows the same numbers the chart draws, for the
  current filters.
- **Record reader.** `IG.panel({onClose})` gives a side panel (a bottom sheet at 420 px) with `.open(content,
  {title})`. Use it for the full record behind a mark: every attribute by its plain name, plus a sparkline or a
  small chart when there's history.

## Story steps (story template only)

`IG.steps({root, nav, staticBox, onStep, drawStatic})` drives a pinned chart from step cards with
IntersectionObserver, step buttons, arrow keys and `#step-N` links. With `prefers-reduced-motion` it renders every
step as a static chart beside its card, and no transitions run. Each step changes the chart in one way: re-sort,
highlight a group, add a note, or fade items in or out.

## Theme and color

- The theme toggle is a set of buttons marked `data-ig-theme="auto|light|dark"`; the library wires them on load
  (`IG.theme.init(root)` re-wires new ones). It sets `html[data-theme]`, keeps the choice in memory only, and
  calls `IG.theme.onChange` and `IG.redraw` handlers so charts redraw with the new tokens.
- `IG.color.cat(i)` returns the i-th categorical token in fixed order; past slot 8 it returns the neutral gray, so
  fold extras into "Other". Assign by entity, never by rank, so filters never repaint survivors.
- `IG.color.seq(t)` returns the sequential step for t from 0 to 1; `IG.color.div(t)` the diverging color for t
  from -1 to 1.
- Text always uses text tokens (`--ig-ink`, `--ig-ink-2`, `--ig-muted`), never series colors.

## Formatting

`IG.fmt.num`, `pct`, `money`, `compact`, `delta` (with a true minus sign), `date`, `week` and `ord`. The locale
comes from `meta.locale`, then `<html lang>`, then en-US. Missing values print "n/a", never "NaN".

## Errors

`IG.errors` records uncaught errors into a hidden element that `shoot.py` reads. A page that logs errors isn't
done.
