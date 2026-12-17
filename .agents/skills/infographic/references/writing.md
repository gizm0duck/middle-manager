# Writing the words on the page

The words are part of the graphic. Write them last, from numbers the page has computed, and check every number
against the data before the page ships.

## Headline

- A declarative sentence that states the finding, with at least one real number and a verb.
- One clause is the target; two is the ceiling. If you need "and", "but" or a semicolon, move the second half into
  the dek or a fact tile.
- Name the comparison: "26% more trips than the control group", not "26% more trips".
- Good: "Teams that review within a day ship 2.4 times as often". Bad: "Review speed analysis", "Some interesting
  patterns in review speed", "Review speed matters!".
- Sentence case. No question headlines, no puns, no exclamation marks.

## Dek

- Two to four short sentences directly under the headline. Each one adds context the headline couldn't hold: who or
  what was measured, over what period, and the one caveat a reader must know.
- No more than one number per sentence. The rest go in fact tiles.

## Fact tiles

- Three to six. Each has a big number and a one-line label that says what the number is and what it is compared
  against.
- Same unit style throughout: "41%", "$4.55", "3.1x", "12 days".
- A tile's number must appear, computed the same way, somewhere in the charts below it.

## Section headings, captions, labels

- Section headings are takeaways ("Cost rises faster than usage after week 30"), not topics ("Cost").
- Every chart gets a one-line caption that says how to read it ("Each dot is a store; further right is more
  revenue per square meter").
- Axis titles carry units. Legend entries and filter options use the plain names from the data's label map.

## Plain language rules

- Short words, active voice, sentence case for every heading, label and button.
- American English spelling unless the reader's locale is known to be different.
- Never an em dash. Use a colon, a semicolon, a comma or two sentences. `check.py` fails the build on one.
- Banned phrases: "load-bearing", "leverage" (as a verb), "robust", "deep dive", "key insights", "it's worth
  noting", "interestingly". `check.py` flags them.
- No tracked uppercase eyebrows or kickers above headings.
- Judgments say who judged: "rated 4.2 of 5 by riders", "graded correct by a reviewer".

## Notes and limits

- End the page with a short "How this was made" or "Limits" note: the source, the period, what was excluded, and
  what is measured against judged.
- If the data is simulated, say so near the top and in the footer.
