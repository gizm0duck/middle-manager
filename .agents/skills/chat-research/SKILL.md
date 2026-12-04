---
name: chat-research
description: >-
  The retrieval playbook for finding things in the team's conversations and
  connected sources (the chat tool, the doc wiki, a connector search, the
  tracker): start from what is already known and fetch only what is new, keep a
  cursor per tracked item, pick the right lookup for the job (a known-item
  lookup by distinctive terms, a time-ordered filtered search, reading a thread
  by id, reading a channel's history), avoid the traps (day-exclusive date
  filters, lagging indexes, duplicate links, times without an offset), say what
  was not searched, link every finding that drives an action, and stop when one
  more search would not change the answer. Use before any research that reads
  chat or connected sources: a catch-up after an absence (the `catch-up` skill),
  a status update's research step (the `status-update` skill), a routine that
  watches a conversation (the `routines` skill), and any "what happened with X",
  "did anyone answer", or "anything new for me" question.
user-invocable: false
---

# Chat research

Searching conversations is cheap per call and expensive in aggregate. The same
thread gets fetched three times, a search that ignores its date filter returns a
month of noise, and a finding with no link can't be checked when it matters.
This skill fixes how you look, so research costs few calls, misses little, and
every claim it produces can be traced back to a message.

**Installation-specific routing lives in memory, not here.** Which tool reaches
which source, which search covers private channels, how to recover when a
connector's auth expires: that is particular to one installation. Read it from
the installation's memory before you start (for example `.mm/memory/tools.md`;
the `durable-memory` skill owns the store), and write down anything you learn
about it there, not in a skill.

## 1. Start from what's known, fetch only what's new

Before the first search:

1. **Load what already exists:** documents in the Command Center on the topic
   (`mm doc list`), the installation's research memory, and open todos
   (`mm todo list`). A catch-up from last week, a status update, or a note that
   says "waiting on the owner's answer in this thread" is the starting point,
   not something to rediscover.
2. **Keep a cursor per tracked item.** For each thread, topic or channel you
   follow, store the last time you checked (with its UTC offset) and the exact
   query or thread id that found it. The next pass runs the same query from that
   cursor and only looks at newer messages. `mm watermark set KEY TIMESTAMP
   --note "<query or thread id>"` keeps one per item (`mm watermark get KEY`
   reads it back); a routine may keep its own in `$MM_STATE_DIR` instead.
3. **Advance the cursor only after you have read and handled what it covers.**
   A cursor moved past a message you skipped hides it for good.

## 2. Pick the lookup for the job

| Job | Lookup | Notes |
| --- | --- | --- |
| Find a thing you know exists | Known-item search with 3 to 7 distinctive terms | Ids, people, product or feature names, an error string. Drop verbs, filler and months ("discussed", "update", "November"); they match everything |
| "Anything new for me?" | Time-ordered, filtered search | Messages to the user, from the key people, after the cursor. Sort by time, not relevance |
| How did something resolve? | Read the thread by its id | The answer is in the replies, which a search often ranks below the question |
| A channel the user owns, or search came back thin | Read the channel's history from the cursor | Search indexes lag behind new messages, private ones especially. An empty search is not an empty channel |

Read a whole channel's history only for those two cases: it is the most
expensive lookup and mostly noise.

## 3. Traps

- **Date filters can be exclusive by day.** An "after the 12th" filter may drop
  everything on the 12th. Search from the day before, then drop messages older
  than the cursor by their exact time.
- **Some searches ignore date filters.** When results come back out of range,
  read each message's time off its permalink or timestamp and filter yourself.
- **The same message arrives under several links.** A link to a reply and a link
  to the same reply inside its thread differ only by a thread parameter. Strip
  that parameter before you dedupe, or one message counts twice.
- **Store every time with its UTC offset.** A bare "09:30" is wrong for someone
  in another timezone and breaks cursor comparisons. Show the user times in
  their own timezone.
- **Your own messages are not news.** Anything posted by the user's account or
  signed by the manager is context, never a new ask.

## 4. Coverage, links and cross-checks

- **Name what wasn't searched.** Every result carries a short coverage note:
  which sources and channels were read, from when to when, and which were not
  (no access, out of scope, out of budget). A report that silently skips a
  source reads as "nothing happened there".
- **Every finding that drives an action carries a link** to the message, page or
  ticket it came from. No link, no action: it goes under "not verified".
- **Cross-check facts between sources.** When the chat says one thing and the
  tracker or the doc wiki says another, trust the one you can link and point at,
  and check the system of record before saying something has not happened (the
  `status-update` skill's rule). When the system of record is a registered
  repository, read it at its latest remote and name the commit, as the runtime
  contract's "Read a repository at its latest remote" says.

## 5. Stop when one more search won't change the answer

Set a rough budget before you start, and stop early once the answer stops moving:

- a known-item lookup: 2 to 4 calls;
- "anything new" across a handful of tracked items: about one call per item,
  plus a thread read for each hit;
- one slice of a broad catch-up: 10 to 25 calls.

Going over the budget is a signal to report what you have, with the coverage
note saying what is left, not to keep searching.
