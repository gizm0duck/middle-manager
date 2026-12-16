# Verify before handing it over

A page isn't done until you have looked at it. The scripts catch the mechanical problems; the screenshots catch the
rest.

## 1. Static checks

```
python3 scripts/check.py page.html
```

Fails on: em dashes, banned phrases, any reference to another file or URL (`src`, `href` on `link`, `@import`,
`url()`, `fetch`, `XMLHttpRequest`), storage APIs (`localStorage`, `sessionStorage`, `indexedDB`,
`document.cookie`), and a missing dummy-data note when `meta.simulated` is true.

Warns on: label text that looks like a code (all caps with digits, snake_case, kebab-case ids), a headline over 20
words or with a semicolon, more `data-ig="chart"` elements than `data-ig="table-view"` elements, and web links
without `target="_blank" rel="noopener"`. Treat every warning as something to fix unless you can say why it's
fine.

Templates mark the parts check.py relies on with `data-ig` attributes: `lib` on the inlined style and script,
`chart` on each major chart, `table-view` on its table disclosure, and `simulated-note` on the dummy-data note.
The data lives in `<script id="ig-data" type="application/json">`.

## 2. Screenshots

```
python3 scripts/shoot.py page.html --out shots/
```

It runs headless Chrome (Chrome or Chromium must be installed; pass `--chrome <path>` if it isn't found) and writes:

- `light.png` and `dark.png` at 1400 px wide, cut into 1800 px bands
- `narrow.png` at 420 px, rendered through an iframe so media queries apply
- `errors.txt` with anything the page's error collector caught (it must be empty)

Options: `--state "#step-3"` or `--state "?metric=cost"` to force a state, and `--click "<css selector>"` (repeatable)
to run clicks in order before the screenshot. Run it for at least one click-through of the main filter and one
metric or display switch.

Some sandboxes block launching a browser. If so, run it outside the sandbox, or ask the user to.

## 3. Look at every band

Read the PNGs and check:

- nothing overlaps or clips: labels, annotations, legends, end labels, table cells
- no empty panels, no "NaN", "undefined" or "Infinity"
- dark mode has its own legible steps; no white boxes on a dark page
- at 420 px panels stack, tables scroll inside their box, tiles wrap
- the headline and tiles match the numbers in the charts

## 4. Re-check the numbers

For every number in the headline, dek and tiles, find where the build computes it and confirm it against the data.

## What the scripts can't check

Real scrolling, animation timing, touch gestures and screen readers. Say so when you hand the page over, and list
what you checked by forcing states.
