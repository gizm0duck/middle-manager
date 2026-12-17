# Choosing a template

Six templates share one look, one library and one set of rules. They differ in the shape of data they read and the
question their main view answers. Pick the one whose main view answers the headline claim, then read its guide.

| Template | The question it answers | Data it reads | Main view | Guide |
|---|---|---|---|---|
| `explorer` | Who or what drives this outcome? | Many records, each with an outcome level, several categorical facets and one number | Ranked outcome bars per facet, linked to filter chips and a record reader | `template-explorer.md` |
| `narrative` | What is the argument, step by step? | Items with groups and categories, an optional time series, and ordered sections, each with a chart `kind` | One chart per section: share bar, waffle, line, change bars, small multiples or ranked table | `template-narrative.md` |
| `matrix` | How does each entity score across many metrics? | Entities with values for several metrics, each metric marked better higher, lower or neither, measured or judged, in or out of the blend | Heat grid with a metric switcher and a 0 to 1 blended score | `template-matrix.md` |
| `comparison` | Did the change work, and what did it cost? | Units in a treatment and a control group, before and after windows, several measures including cost | Both groups' lines indexed to the before window, then per-unit effects with noise bands | `template-comparison.md` |
| `story` | What should the audience see, in order? | Items with several measures, plus ordered steps that each set a sort, a highlight and notes | A pinned dot plot that the step cards re-sort and annotate, then explorable sections | `template-story.md` |
| `timeseries` | How did it change over time, and where? | Periods (days, weeks or months), one or more groupings of series, several measures, events and shaded periods | One large line chart with a range brush, index and change modes, and a "what changed" table | `template-timeseries.md` |

## Telling close calls apart

- **Explorer or matrix.** Explorer is for hundreds or thousands of records whose attributes are categories, and
  the outcome is a level each record lands in. Matrix is for tens of entities, each with many numeric scores.
- **Narrative or story.** Both carry an argument. Narrative is read at the reader's own pace, with each section
  explorable. Story is presented: one pinned chart changes step by step. Use story only when someone will walk an
  audience through it, or when the user asks for scrollytelling.
- **Comparison or timeseries.** If there is a control group or a before and after window and the question is
  "did it work", use comparison. If the question is "what happened over time" without a designed contrast, use
  timeseries.
- **Matrix or comparison.** Matrix ranks many entities on many metrics. Comparison measures one change's effect
  on a few measures.

## What every template expects

- `meta.title`, `meta.dek` and `meta.simulated` are required everywhere; most templates also take `meta.source`,
  `meta.period`, `meta.limits` and `meta.locale`.
- Fact tiles are either listed in `meta.tiles` (narrative, matrix, story) or computed live from the data so they
  follow the filters (explorer, comparison, timeseries). The schema says which.
- A `labels` map gives every category id its plain name. The order of a label map fixes the categorical colors.
- Every field is documented with a `description` in `templates/<name>.schema.json`. That file is the source of
  truth for the data shape; the guide has a compact example.

## Examples

`examples/<name>/` holds a prep script and its data file for each template, all on the same dummy dataset in
`examples/data/`. Built pages aren't shipped; to see one, build it into a scratch folder:

```
python3 scripts/build.py --template <name> --data examples/<name>/data.json --out <scratch>/<name>.html
```

Use them to see layout and to copy the prep pattern (compute every number, assert every claim). Never reuse their
wording, numbers or topic.

If no template fits, start from `assets/shell.html` and keep every rule in `criteria.md`.
