---
name: infographic
description: Build an interactive, explorable infographic page from any dataset, as one self-contained HTML file with linked filters, drill-down views, annotated charts, fact tiles, table views, and light and dark modes. Six templates cover record explorers, multi-section arguments, metric matrices, before-and-after or treatment-against-control comparisons, scroll-driven stories, and time series. Use when someone asks for an infographic, an interactive data page, an explorable or drill-down report, a data story, scrollytelling, a visual results page, or "make this data into something people can explore". For a single chart, not a page, use a dataviz skill if one is available.
---

# Interactive infographics

This skill builds a single HTML page that people explore: dense, calm, and precise. The reader can filter,
drill into any number that matters, and see the same data from several angles. The page is not a written report
with charts dropped in, and it is not a slide deck.

Everything a page needs ships with the skill: design tokens and component styles (`assets/house.css`), a small
chart library with no dependencies (`assets/charts.js`, exposed as `window.IG`), six templates, and scripts that
build, check and screenshot the result. Paths below are relative to this skill's directory.

## Procedure

Do these in order. Don't skip the last three.

1. **Find the story in the data.** Answer the five questions in `references/data.md` ("Find the story first").
   Write down the headline claim and the two or three angles a reader would drill into. If the data doesn't
   support a claim, don't make it.
2. **Pick a template** from the table below. Then read `references/template-<name>.md`.
3. **Shape the data.** Write a small prep script that reads the source data, computes every number, and writes
   one JSON file that matches `templates/<name>.schema.json`. The headline, dek, tiles, section headings and
   annotation text are computed or asserted in that script, never typed from memory. Each `examples/<name>/prep.py`
   shows how.
4. **Write the words** by the rules in `references/writing.md`: a one-clause takeaway headline with a number, a
   dek of two to four short sentences, three to six fact tiles, and takeaway section headings.
5. **Build:**
   `python3 scripts/build.py --template <name> --data data.json --out page.html`
   It validates the data against the schema, inlines the styles, library and data, and runs the checks.
6. **Check and look:** follow `references/verify.md`. Run `scripts/shoot.py` for light, dark and 420 px, plus at
   least one scripted click-through, then read every screenshot band yourself and fix what you see.
7. **Re-check the numbers** in the headline, dek and tiles against the data.
8. **Hand over** the page as a file. Work in its own folder,
   `<MM_HOME>/exports/infographics/<short-name>/`: the prep script, `data.json`, `page.html` and `shots/` all go
   there, never in a managed repository's checkout or the Middle Manager repository. Give the user the absolute
   path to `page.html` (it opens in any browser by double-click or `open <path>`) and send the file itself when
   it goes to someone else. It isn't a Command Center document (`mm doc add`): those render in frames that run no
   scripts, so the page would not work there. Say what you verified and what you couldn't (real scrolling, hover,
   touch).

## Templates

| Template | Use when | Signature components |
|---|---|---|
| `explorer` | Many records with several attributes; "who or what drives this outcome?" | Linked facet filters, ranked outcome bars, record reader |
| `narrative` | One argument in ordered sections, each with a chart and its claim | Section charts chosen by kind, linked highlights, short text |
| `matrix` | Entities scored on several metrics | Heat grid, metric switcher with lower-is-better flip, 0 to 1 blend, ranking |
| `comparison` | Two groups, or before and after: treatment against control | Effect bars with intervals, both groups' raw lines, cost of the change |
| `story` | A guided walkthrough for presenting; the only scroll-driven template | Pinned chart with step cards, step buttons and keys, reduced-motion layout |
| `timeseries` | Time is the main axis | Range brush with presets, index and change modes, events, "what changed" table |

When two templates fit, choose the one whose main chart answers the headline claim. `references/templates.md`
has the longer comparison and the data shape of each one. Worked examples on a dummy dataset live in
`examples/<name>/` (prep script and data; build one to see the page). They show layout only, so never copy their
wording or numbers.

If no template fits, start from `assets/shell.html`, which has the page frame and one example chart wired to the
library, and keep every rule below.

## Rules for every page

These come from `references/criteria.md`, which is the full checklist.

- **An infographic, not a story.** Explorable sections with linked views. Scroll-driven steps only in `story`.
- **Headline states the takeaway** with a real number, in one clause (two at most). Short dek. Fact tiles.
- **Descriptive names, never codes**, in every label, legend, filter and table. Keep a `labels` map in the data.
- **Equal weight** for cost, time and volume next to quality or outcome metrics.
- **Measured kept apart from judged**, and judgments labeled as such.
- **Show uncertainty** wherever it exists, with a caption naming the band.
- **Filter state always visible**, with counts that update.
- **Every major chart has a table view** ("Show these numbers as a table").
- **One sequential hue for good-to-bad grids**, deepest on the best value, flipped for lower-is-better metrics.
- **Annotate on the chart**: one or two notes with leader lines, on the marks that carry the takeaway.
- **One y-axis per chart.** Never a dual axis.
- **Color follows the entity**, in the fixed categorical order, with a legend plus direct labels.
- **Simulated data says so** on the page, near the top and in the footer.
- **One self-contained file**: no external requests, fonts or images by URL, and no localStorage,
  sessionStorage, IndexedDB or cookies. State lives in memory and the URL hash. Every template carries a
  Content-Security-Policy meta tag that lets the browser load nothing from the network (inline scripts and
  styles, `data:` images and fonts only); keep it, and `check.py` fails a page without it.
- **Works in light and dark** (system setting plus a manual toggle) **and at 420 px**.
- **Plain American English, sentence case, no em dashes.** `check.py` enforces the mechanical parts.

## Styling and branding

Templates use only the `--ig-*` tokens and `ig-` classes from `assets/house.css`. To apply a brand, change the
token blocks at the top of `house.css` (light and both dark blocks), then re-run `scripts/validate_palette.js` on
the categorical and sequential colors in both modes (`--tiles` for the sequential ramp, whose palest step must
still read as a drawn tile). Never hard-code a color in a template. If the `dataviz`
skill is installed, follow it for chart forms, mark specs and palette checks; `references/data.md` summarizes
what these pages need.

## Reference files

| File | Read it when |
|---|---|
| `references/criteria.md` | Always: the checklist every page meets |
| `references/templates.md` | Choosing between templates; data shape summary |
| `references/template-<name>.md` | After choosing: sections, data shape, components, verification states |
| `references/components.md` | Building or changing a component; the `IG` library API |
| `references/data.md` | Finding the story, choosing chart forms, color, normalizing, uncertainty |
| `references/writing.md` | Writing the headline, dek, tiles, headings and captions |
| `references/anti-patterns.md` | Before handing over: what to avoid |
| `references/verify.md` | Building, checking and screenshotting |

## Scripts

| Script | Does |
|---|---|
| `scripts/build.py --template <name> --data <json> --out <html>` | Validates data, inlines assets, runs checks |
| `scripts/check.py <html> [--json]` | Static checks: the no-network Content-Security-Policy, em dashes, banned phrases, external requests, storage, dummy note, codes, table views |
| `scripts/shoot.py <html> --out <dir> [--state ...] [--click ...]` | Headless Chrome screenshots in light, dark and 420 px, with the network blocked, plus page errors (a blocked request is one) |
| `node scripts/validate_palette.js "<hex,...>" --mode light\|dark` | Color-blind and contrast checks for a palette |

`shoot.py` needs Chrome or Chromium and may need to run outside a sandbox.
