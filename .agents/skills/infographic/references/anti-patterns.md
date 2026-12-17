# What to avoid

If the page matches an entry here, fix it before shipping.

| Don't | Do instead |
|---|---|
| A wall of text under the headline | A dek of two to four short sentences, numbers moved into fact tiles |
| A topic-label headline ("Q3 overview") | A declarative takeaway with a number |
| Scroll-driven steps outside the story template | Explorable sections with filters, linked views and detail panels |
| Codes, IDs or variable names as labels | Plain names from a label map; a code, if needed, muted after the name |
| Quality shown big, cost in a footnote | Cost, time and volume side by side with quality, at the same size |
| Measured and judged numbers mixed in one column | Separate columns or panels, judgments labeled as judgments |
| A dual-axis chart | Two charts, small multiples, or both series indexed to a common base |
| A rainbow or multi-hue scale for magnitude | One hue, light to dark |
| Diverging colors with a hue at the midpoint | Two hues with a neutral gray midpoint |
| Categorical colors assigned by rank, or recycled after the palette ends | A fixed order by entity; fold extras into "Other" or small multiples |
| Color as the only way to tell series apart | A legend plus direct labels, or texture |
| A number on every point | One or two annotations with leader lines, on the marks that carry the story |
| Data only reachable on hover | A "Show these numbers as a table" disclosure under each major chart |
| Filters with no visible state | A "Showing: ... · Clear" line and counts that update |
| A filter that repaints the remaining series in new colors | Colors stay attached to the entity |
| Bars that don't start at zero | Zero baseline for bars; dot plots if the range is narrow |
| Averages with no spread when the data is noisy | A band, range ticks or interval, with a caption naming it |
| A wide table with wrapping cells and grouped headers | Metrics as rows and groups as columns, short headers, inline bars |
| Percent change on a tiny base presented as a headline | Show the absolute numbers next to the percent |
| A headline number that isn't on any chart | Every tile and headline number appears in a chart or table below |
| Simulated or filled-in data with no note | "Dummy data" note at the top and in the footer |
| External fonts, CDNs, analytics or images by URL | Everything inline; system font stacks |
| localStorage, sessionStorage, IndexedDB or cookies | Keep state in memory and the URL hash |
| Animations that ignore reduced motion | Honor `prefers-reduced-motion`: no transitions, static layouts |
| A page that only works at desktop width | Stacked panels and contained table scroll at 420 px |
| Brand colors invented outside the tokens | Change the tokens in `house.css` for a brand; never hard-code hex in a template |
