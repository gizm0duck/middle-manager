---
name: export-proposals
description: >-
  Turn a proposal (`mm doc export`) or a map (`mm map export`) into one standalone
  HTML file that opens offline from disk, with the house design and none of the
  Command Center around it: no nav, forms or comment boxes, in-app links turned
  into plain text, linked maps embedded read-only, decisions shown as static text.
  Use when the user wants to share a proposal or map with someone outside the
  Command Center, attach it to a ticket or a doc, archive a decision, or hand over
  a plan. Covers when to export, the commands, checking the file as a stranger
  would before it goes anywhere, verifying that it renders, and confirming with
  the user before anything is published.
user-invocable: true
---

# export-proposals

A proposal in the Command Center lives in the app: the reader comments on it,
answers its decisions on the deck, and follows its links to maps and history. Someone
outside the app, such as a teammate, a reviewer on a ticket, or next year's reader of
an archive, has none of that. An export is the same proposal as one file they can
open anywhere: the content, in the house design, read-only.

## When to export

| The user wants to | Do this |
| --- | --- |
| Share a proposal with someone who doesn't use this Command Center | `mm doc export KEY` |
| Attach a plan or decision to a ticket, a pull request or a doc | `mm doc export KEY` |
| Archive a decision once it is made, with the answer on record | `mm doc export KEY`, after the cards are answered |
| Hand a plan over to another team or person | `mm doc export KEY`, maybe `--with-comments` |
| Show one map on its own | `mm map export KEY` |
| Get the user's own comments or answers | Not an export: that is the app (`review-surfaces`) |

## The commands

```bash
mm doc export KEY [--out PATH] [--with-comments] [--no-maps]
mm map export KEY [--out PATH]
```

- The file goes to `<MM_HOME>/exports/KEY.html` (maps: `exports/maps/KEY.html`),
  and the command prints the path. `--out` writes it somewhere else.
- A document (`--kind document`) comes out as its one page, as it reads in the
  app, with none of the app's annotation markers; its maps and decisions follow
  the page, and its comments (with `--with-comments`) are listed after it, each
  with the text it was on.
- A link in the proposal to a map that exists becomes a link to a read-only copy of
  that map, embedded after the section that first mentions it: the same explorer
  (hover, panel, filters, walks, the table) without the comment box. `--no-maps`
  puts a plain table of the map's pieces there instead, which is better for a
  printout or a reader who only skims.
- A link to a deck card points at that decision, listed at the end as text: the
  question, the options with the recommended one marked, and the answer if there
  is one. The decisions on an embedded map are listed too.
- Other links into the app (proposals, history, the deck) become plain text marked
  "(in Middle Manager)", since they can't work outside it. `https://` links stay
  and open in a new tab.
- Comments and the manager's replies are left out unless you pass
  `--with-comments`. They are often internal; include them only when the user
  says the reader should see the discussion.
- An HTML section is shown in a frame that runs no scripts, and the file loads
  nothing from the network (its Content-Security-Policy forbids it). An image a
  section points at on the web does not appear.

Export again after the proposal changes. The file is a snapshot: its meta line
says which revision and when it was exported.

## Check it before it goes anywhere

The file is a copy of installation content, and installation content names things.
Before you hand it over, read it the way the recipient will:

1. **Open it and read it as a stranger.** Does it make sense without the app? A
   sentence like "the call on your deck" or "as we discussed" may need rewording
   in the proposal (revise it with `mm doc add`, then export again).
2. **In-app references became plain text.** Search the file for "(in Middle
   Manager)" and make sure none of them was the one thing the reader needed. If
   one was, link the map in the proposal (so it embeds), or put the content in.
3. **No comments leaked.** Unless you passed `--with-comments`, the file has no
   "Comments" heading. If you did, read every comment and reply.
4. **Nothing the recipient shouldn't see.** Proposals, maps and decisions often
   name private repositories, people, customers, hosts or internal tickets. Look
   for each, and for anything quoted from logs or messages. When in doubt, ask the
   user, and revise the proposal rather than hand-editing the export.

## Verify that it renders

Open the file in a browser (`open PATH` on macOS) or take a headless screenshot
of it as `file://PATH`, in light and dark and at a narrow width:

```bash
chromium --headless=new --disable-gpu --user-data-dir="$(mktemp -d)" \
  --window-size=1400,1800 --screenshot=export.png "file://$PATH"
```

Add `--force-dark-mode` for the dark theme. Look at the picture: the title, every
section, the embedded maps, the decisions. Headless captures sometimes leave an
embedded map blank because it is drawn in a separate frame; adding
`--disable-features=IsolateSandboxedIframes` to the screenshot command (not to the
file) shows it. A real browser draws it either way.

## Publishing is outward-facing

This skill makes a file. It doesn't publish one. Attaching it to a ticket, posting
it to a chat, uploading it to a wiki or a file share, or emailing it puts
installation content in front of people outside it. Confirm with the user first:
say where it will go and who will be able to read it, and wait for a yes. Never
publish an export as a side effect of another task.
