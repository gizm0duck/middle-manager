"""A one-time triage of an installation's existing memory into learnings, notes and an archive.

Before learnings and notes were told apart (issue #153), everything the manager
was told went into Markdown files under ``<MM_HOME>/memory`` and loaded into
every session. Measured on one long-running installation on 2026-12-03,
``preferences.md`` was 49 KB and mixed lasting rules with timers ("a 10-minute
audit"), dated one-off approvals and instructions for programs that had ended;
the open to-do list held 385 items, most from work that was long over.

``mm memory triage`` reads the rule files (``preferences.md`` and
``relationships.md``) and the open to-do list, and suggests a class for every
entry. ``improvements.md`` (the history of performance reviews) and each
repository's ``notes.md`` (its reference sheet of facts, which workers read and
extend) are kept as they are.

- **learning**, only for a correction from the user (a quoted span attributed to
  them, or an explicit attribution with a date) or a problem with its evidence
  (an incident with a pull request, commit, task or date). The quote is only ever
  the user's own words; without them the learning names where it was recorded;
- **note**, with a retire condition guess (a date, the task, run, plan or pull
  request it names, or by hand);
- **retire now**: it names work that is over, it is a timer or cadence (those
  become routines or the heartbeat's job, never notes), a one-off approval, or a
  handoff;
- **ask**: none of these. It needs the user's call, and applying leaves it in place.

The suggestions go into one document for the user (``memory-triage``) and one
card asks whether to apply them. Applying creates the learnings and notes in
mm's state and moves their original text, and the retired entries', into an
archive file next to the original (``preferences.archive.md``), leaving a
one-line pointer. Nothing is ever deleted. A to-do suggested for retirement is
dropped (its row stays); other to-dos stay on the list.

The classifier is plain pattern matching, in :func:`classify`; each rule is
named so a wrong suggestion is easy to trace.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from middle_manager import memory
from middle_manager.memory_sweep import Facts, work_refs
from middle_manager.state import store

DOC_KEY = "memory-triage"
CARD_KEY = "memory-triage:apply"
#: A dated entry about work under way is over when its date is this old.
DATED_WORK_DAYS = 30
CLASSES = ("learning", "note", "retire", "ask")
CLASS_HEADINGS = {
    "learning": "Lasting learnings",
    "note": "Notes for work under way",
    "retire": "Retire now",
    "ask": "Needs your call",
}

# --------------------------------------------------------------------------- #
# Entries
# --------------------------------------------------------------------------- #


@dataclass
class Entry:
    """One bullet (with its nested lines) or paragraph of a memory file."""

    label: str
    start: int  # 1-based, inclusive
    end: int  # 1-based, inclusive
    text: str
    heading: str = ""


@dataclass
class Suggestion:
    label: str
    line: int
    end: int
    text: str
    cls: str
    reason: str
    rule: str
    scope: str = "installation"
    source: str = ""
    quote: str = ""
    evidence: list[str] = field(default_factory=list)
    retire_when: str = ""
    routine: bool = False
    #: For a learning, the latest date the entry gives (when the user said it).
    since: str = ""

    @property
    def where(self) -> str:
        if self.label.startswith("todo:"):
            return f"to-do #{self.label[5:]}"
        return f"{self.label} line {self.line}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "where": self.where,
            "label": self.label,
            "line": self.line,
            "text": self.text,
            "class": self.cls,
            "reason": self.reason,
            "rule": self.rule,
            "scope": self.scope,
            "source": self.source,
            "quote": self.quote,
            "evidence": self.evidence,
            "retire_when": self.retire_when,
            "routine": self.routine,
            "since": self.since,
        }


_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
_POINTER = "> "


def parse_entries(label: str, text: str) -> list[Entry]:
    """Bullets and paragraphs of a Markdown file, with their line spans.

    A nested bullet or an indented line belongs to the bullet above it. Headings,
    blockquotes (the pointer a triage leaves), HTML comments and front matter are
    not entries; a fenced block belongs to the entry it sits in.
    """
    if label.startswith("todo:"):
        lines = (text or "").splitlines() or [""]
        return [Entry(label, 1, len(lines), " ".join(x.strip() for x in lines).strip())]
    entries: list[Entry] = []
    heading = ""
    current: dict[str, Any] | None = None
    fenced = False
    lines = (text or "").splitlines()

    def close() -> None:
        nonlocal current
        if current is not None:
            body = " ".join(x for x in current["parts"] if x).strip()
            if body:
                entries.append(Entry(label, current["start"], current["end"], body, heading))
        current = None

    in_front = bool(lines) and lines[0].strip() == "---"
    for n, line in enumerate(lines, start=1):
        if in_front:
            if n > 1 and line.strip() == "---":
                in_front = False
            continue
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced = not fenced
            if current is not None:
                current["end"] = n
            continue
        if fenced:
            if current is not None:
                current["end"] = n
            continue
        heading_match = _HEADING.match(line)
        if heading_match:
            close()
            heading = heading_match.group(1)
            continue
        if not stripped:
            close()
            continue
        if stripped.startswith((_POINTER.strip(), "<!--")):
            close()
            continue
        bullet = _BULLET.match(line)
        indent = len(line) - len(line.lstrip())
        if bullet and indent <= 1:
            close()
            current = {"start": n, "end": n, "parts": [bullet.group(2).strip()], "bullet": True}
        elif current is not None and (indent > 0 or not current["bullet"]):
            text_part = bullet.group(2).strip() if bullet else stripped
            current["parts"].append(text_part)
            current["end"] = n
        else:
            close()
            current = {"start": n, "end": n, "parts": [stripped], "bullet": False}
    close()
    return entries


def _template_texts() -> frozenset[str]:
    """Entries the seeded files start with: never memory, never triaged."""
    seeds = [
        memory._PREFERENCES,
        memory._RELATIONSHIPS,
        memory._IMPROVEMENTS,
        memory._INDEX,
        memory._repo_notes_template("example", None, None),
    ]
    return frozenset(_norm(e.text) for s in seeds for e in parse_entries("seed", s))


def _norm(text: str) -> str:
    return " ".join((text or "").split()).lower()


_SEED_FACT = re.compile(r"^(?:Remote|Default branch|Registered):\s", re.I)

# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #

_DATE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
_TIMER = re.compile(
    r"\bevery\s+(?:\d+(?:\s*[-–]\s*\d+)?\s*|few\s+|couple(?:\s+of)?\s+|other\s+)?"
    r"(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|ticks?|morning|evening|"
    r"night|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|\b\d+[- ]?(?:second|minute|min|hour)s?\b[- ](?:audit|patrol|check|poll|sweep|loop|"
    r"watch|timer|cadence|cycle|check-?in|heartbeat)"
    r"|\b(?:patrol|cron|polling loop)\b",
    re.I,
)
_HANDOFF = re.compile(
    r"\bhand-?off\b|\bpickup prompt\b|\bnext session\b|\bpick(?:s|ed)? up (?:where|from)\b",
    re.I,
)
_APPROVAL = re.compile(
    r"\b(?:approved|approval|pre-?approved|go-?ahead|okayed|ok'd|signed off|sign-off|"
    r"green-?lit|allowed to)\b",
    re.I,
)
_STANDING = re.compile(
    r"\b(?:always|never|in perpetuity|from now on|standing|every time|by default|"
    r"going forward|any ?time|forever|whenever)\b",
    re.I,
)
_ONE_OFF = re.compile(r"\b(?:this|once|one-off|one-time|today|tonight|for now)\b", re.I)
_UNDER_WAY = re.compile(
    r"\b(?:in[- ]flight|right now|currently|for now|this week|today|tonight|tomorrow|"
    r"pending|awaiting|waiting on|in progress|under ?way|next steps?|then stop|"
    r"until .{1,40}\b(?:lands?|merges?|ships?|ends?|finish(?:es)?))\b",
    re.I,
)
_RULE = re.compile(
    r"\b(?:always|never|must|should|don'?t|do not|prefer|prefers|default|rule|only|instead|"
    r"whenever|every time|avoid)\b",
    re.I,
)
#: A quoted span attributed to the user: ``Name: "..."``, ``(Name, date): "..."``,
#: ``the user said "..."``. A quoted span with no speaker (a label, a command) is
#: never taken for the user's words.
_SPEAKER = r"(?:[Tt]he user|[Uu]ser|[A-Z][a-z][\w-]*)"
_QUOTE = re.compile(
    rf"(?:\b{_SPEAKER}\b[^\"“\n]{{0,40}}?\b(?:said|says|asked|wrote|replied|told \w+)\b"
    rf"[,:]?\s*|\b{_SPEAKER}\s*(?:\([^)\n]{{0,30}}\))?:\s*"
    r"|\((?:[A-Z][\w-]*|user),?\s+20\d\d-\d\d-\d\d\):?\s*"
    r"|\((?:[A-Z][\w-]*|user)\):\s*)"
    r"(?:\*{1,2}\s*)?[“\"]([^”\"\n]{4,})[”\"]"
)
#: Capitalised words that open a label, not a speaker: ``Note: "..."``.
_NOT_SPEAKERS = frozenset(
    [
        "note",
        "example",
        "rule",
        "why",
        "how",
        "also",
        "see",
        "title",
        "label",
        "status",
        "message",
        "text",
        "error",
        "output",
        "command",
        "usage",
        "default",
        "warning",
        "tip",
        "result",
        "reason",
    ]
)
_SAID = re.compile(
    r"\b(?:user|they|he|she)\s+(?:said|says|asked|wants|told|prefers|corrected)\b", re.I
)
#: An explicit attribution with a date: ``(Name 2026-09-16)`` or ``(user, 2026-09-16)``.
_ATTRIBUTION = re.compile(r"\((?:[A-Z][\w-]*|user),?\s+20\d\d-\d\d-\d\d\)")
_PROBLEM = re.compile(
    r"\b(?:incident|broke|broken|failed|failure|failing|cost|trap|bug|regression|outage|"
    r"measured|root cause|because|turned out|found that)\b",
    re.I,
)
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


def _dates(text: str) -> list[date]:
    out = []
    for raw in _DATE.findall(text or ""):
        try:
            out.append(date.fromisoformat(raw))
        except ValueError:
            continue
    return out


def _scope(label: str, text: str, repos: Iterable[str]) -> str:
    known = set(repos)
    match = re.match(r"^repos/([^/]+)/", label)
    if match and match.group(1) in known:
        return f"repo:{match.group(1)}"
    named = [r for r in sorted(known) if re.search(rf"(?<![\w-]){re.escape(r)}(?![\w-])", text)]
    return f"repo:{named[0]}" if len(named) == 1 else "installation"


def _quote(text: str) -> str:
    """The user's own words in ``text``: a quoted span attributed to them, or nothing."""
    for match in _QUOTE.finditer(text or ""):
        speaker = re.match(r"\W*([A-Za-z][\w-]*)", match.group(0))
        if speaker and speaker.group(1).lower() in _NOT_SPEAKERS:
            continue
        return match.group(1).strip()
    return ""


def _citations(text: str, refs: list[tuple[str, str]]) -> list[str]:
    """The pull requests, commits, tasks and runs ``text`` cites."""
    found = [f"{kind} {ref}" for kind, ref in refs if kind in ("pr", "task", "run")]
    found += [f"commit {sha}" for sha in _SHA.findall(text) if not sha.isdigit()]
    return found


def classify(
    entry: Entry,
    *,
    facts: Facts | None = None,
    repos: Iterable[str] = (),
    today: date | None = None,
) -> Suggestion:
    """The suggested class for one entry, with the reason in plain words."""
    today = today or datetime.now(UTC).date()
    text = entry.text
    context = f"{entry.heading} {text}"
    scope = _scope(entry.label, text, repos)

    def make(cls: str, rule: str, reason: str, **kw: Any) -> Suggestion:
        return Suggestion(
            entry.label, entry.start, entry.end, text, cls, reason, rule, scope=scope, **kw
        )

    standing = bool(_STANDING.search(text))
    if _TIMER.search(text):
        return make(
            "retire",
            "timer",
            "a timer or cadence: timers are never notes; make it a routine or the "
            "heartbeat's job (`mm routine suggest`)",
            routine=True,
        )
    if _HANDOFF.search(context) and not standing:
        return make("retire", "handoff", "a handoff for a session that has already resumed")

    refs = work_refs(text, facts.plan_keys if facts else ())
    states = [(kind, ref, *facts.work(kind, ref)) for kind, ref in refs] if facts else []
    live = [(k, r) for k, r, state, _ in states if state == "live"]
    over = [why for _, _, state, why in states if state == "over"]
    dates = _dates(context)
    if _APPROVAL.search(text) and not standing and (refs or dates or _ONE_OFF.search(text)):
        if live:
            kind, ref = live[0]
            return make(
                "note",
                "approval",
                f"an approval for work still under way; it lasts until {kind} {ref} ends",
                retire_when=f"{kind}:{ref}",
            )
        return make("retire", "approval", "a one-off approval for work that is done")
    if over and not live:
        return make("retire", "work-over", "it names work that is over: " + "; ".join(over))
    if live:
        kind, ref = live[0]
        return make(
            "note",
            "work-live",
            f"it serves {kind} {ref}, which is still under way",
            retire_when=f"{kind}:{ref}",
        )
    future = sorted(d for d in dates if d > today)
    if future:
        when = future[-1].isoformat()
        return make(
            "note", "dated", f"it holds until {when}", retire_when=f"date:{future[-1].isoformat()}"
        )
    if _UNDER_WAY.search(text):
        if dates and (today - max(dates)).days > DATED_WORK_DAYS and not _RULE.search(text):
            return make(
                "retire",
                "dated-work",
                f"it is about work under way on {max(dates).isoformat()}, long since over",
            )
        return make("note", "under-way", "it is about work under way", retire_when="manual")
    quote = _quote(text)
    when = max(dates).isoformat() if dates else ""
    recorded = f"recorded in {entry.label} line {entry.start}" + (f" ({when})" if when else "")
    if quote or (when and (_SAID.search(text) or _ATTRIBUTION.search(context))):
        return make(
            "learning",
            "correction",
            "a correction from the user"
            + (", in their own words" if quote else f", attributed to them on {when}"),
            source="correction",
            quote=quote,
            evidence=[recorded],
            since=when,
        )
    cited = _citations(text, refs)
    if _PROBLEM.search(text) and (cited or when):
        return make(
            "learning",
            "problem",
            "a lasting rule from a problem it cites",
            source="problem",
            evidence=[*cited, recorded],
            since=when,
        )
    return make(
        "ask",
        "unclassified",
        "not a correction from the user, not a problem with evidence, and not tied to "
        "work: your call whether it is a learning, a note, or retired",
    )


def triage_suggestions(
    text_blocks: Iterable[tuple[str, str]],
    *,
    facts: Facts | None = None,
    repos: Iterable[str] = (),
    today: date | None = None,
) -> list[Suggestion]:
    """A suggestion for every entry of every block, in order.

    ``text_blocks`` is ``(label, text)`` pairs: a memory file's path relative to
    the memory directory (``preferences.md``, ``repos/<name>/notes.md``), or
    ``todo:<id>`` for one to-do.
    """
    repos = list(repos)
    seeds = _template_texts()
    out: list[Suggestion] = []
    for label, text in text_blocks:
        for entry in parse_entries(label, text):
            if _norm(entry.text) in seeds or _SEED_FACT.match(entry.text):
                continue
            out.append(classify(entry, facts=facts, repos=repos, today=today))
    return out


# --------------------------------------------------------------------------- #
# Reading the installation
# --------------------------------------------------------------------------- #

#: The rule files triage reads, beside the open to-do list.
FILES = ("preferences.md", "relationships.md")
#: Memory files triage leaves exactly as they are, and why.
KEPT_AS_IS = (
    "`improvements.md` stays as the curated history of performance reviews",
    "each repository's `notes.md` stays as that repository's reference sheet of facts, "
    "which its workers read and extend",
)


def memory_files() -> list[tuple[str, Path]]:
    """The rule files triage reads, as (label, path), the ones that exist."""
    root = memory.memory_dir()
    return [(name, root / name) for name in FILES if (root / name).is_file()]


def untriaged_reminder(conn: sqlite3.Connection) -> str | None:
    """One line for every session start while older memory files hold entries nothing loads.

    Session start loads only learnings and notes, so an installation updated from the
    Markdown layout would silently stop seeing its old rules. Applying the triage moves
    out everything it can sort, so what is still found is what needs the user's call.
    """
    files = [(label, path.read_text(encoding="utf-8")) for label, path in memory_files()]
    found = triage_suggestions(files) if files else []
    if not found:
        return None
    names = ", ".join(sorted({s.label for s in found}))
    sortable = sum(1 for s in found if s.cls != "ask")
    if sortable:
        return (
            f"{len(found)} entries in {names} no longer load at session start: "
            "`mm memory triage` sorts them into learnings and notes."
        )
    # Triage leaves "ask" entries where they are, so naming it again would change
    # nothing. Say what does clear them.
    return (
        f"{len(found)} entries in {names} need the user's call (nothing loads them): raise "
        "them with the user, then record each with `mm learn add` or `mm note add`, or "
        "move it out of the file."
    )


def blocks(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    found = [(label, path.read_text(encoding="utf-8")) for label, path in memory_files()]
    found += [(f"todo:{r['id']}", r["text"]) for r in store.list_todos(conn, status="open")]
    return found


def _context(conn: sqlite3.Connection) -> tuple[Facts, list[str]]:
    from middle_manager import memory_sweep

    return memory_sweep.facts_from_state(conn), [r["name"] for r in store.list_repos(conn)]


def suggestions(conn: sqlite3.Connection, *, today: date | None = None) -> list[Suggestion]:
    facts, repos = _context(conn)
    found = triage_suggestions(blocks(conn), facts=facts, repos=repos, today=today)
    return _age_todos(conn, found, today or datetime.now(UTC).date())


def _age_todos(conn: sqlite3.Connection, found: list[Suggestion], today: date) -> list[Suggestion]:
    """An old to-do nobody touched is retired, unless it waits on the user.

    A to-do is a note by nature: it serves work under way. One left untouched for
    longer than DATED_WORK_DAYS is suggested for retirement with its last-touched
    date, whatever its text looks like (an old status snapshot reads like a lesson).
    A to-do waiting on the user stays theirs to decide.
    """
    rows = {f"todo:{r['id']}": r for r in store.list_todos(conn, status="open")}
    out = []
    for s in found:
        row = rows.get(s.label)
        if row is not None and s.cls != "retire" and not row["blocked_on"]:
            touched = _date_of(row["updated_at"] or row["created_at"])
            if touched is not None and (today - touched).days > DATED_WORK_DAYS:
                s = replace(
                    s,
                    cls="retire",
                    rule="stale-todo",
                    reason=f"an old to-do: untouched since {touched.isoformat()} and not "
                    "waiting on you",
                    retire_when="",
                )
        out.append(s)
    return out


def _date_of(value: str | None) -> date | None:
    try:
        return datetime.fromisoformat(str(value)).date() if value else None
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# The document and the card
# --------------------------------------------------------------------------- #


def document(found: list[Suggestion], *, today: date) -> str:
    counts = {c: sum(1 for s in found if s.cls == c) for c in CLASSES}
    files = sorted({s.label for s in found if not s.label.startswith("todo:")})
    todos = sum(1 for s in found if s.label.startswith("todo:"))
    lines = [
        "# Memory triage",
        "",
        f"On {today.isoformat()} I read {len(files)} memory file(s) "
        f"({', '.join(files) or 'none'}) and {todos} open to-do(s), and suggest a class for "
        f"each of {len(found)} entries: {counts['learning']} lasting learning(s), "
        f"{counts['note']} note(s) for work under way, {counts['retire']} to retire now, and "
        f"{counts['ask']} that need your call.",
        "",
        "A learning is only suggested for a correction from you (your own words, or one "
        "attributed to you with a date) or a problem with its evidence. Applying records the "
        "learnings and notes in mm and moves their original text, and the retired entries', "
        "into an archive file next to its file (for example `preferences.archive.md`), with "
        "a one-line pointer left behind. Entries that need your call stay where they are. "
        "Nothing is deleted. To-dos marked to retire are dropped, a to-do that becomes a "
        "learning or a note is closed with a pointer to it, and the rest stay on the list. "
        "A to-do waiting on someone is never closed (a learning in it is still recorded). "
        "Comment on anything I got wrong before you apply it.",
        "",
        "Kept as they are, not triaged: " + "; ".join(KEPT_AS_IS) + ".",
    ]
    for cls in CLASSES:
        group = [s for s in found if s.cls == cls]
        lines += ["", f"## {CLASS_HEADINGS[cls]} ({len(group)})", ""]
        if not group:
            lines.append("None.")
        for s in group:
            facts = []
            if cls == "learning":
                facts = [f"scope {s.scope}", f"source {s.source}"]
            elif cls == "note":
                facts = [f"scope {s.scope}", f"retires {s.retire_when or 'by hand'}"]
            elif s.routine:
                facts = ["make it a routine"]
            tail = f" ({', '.join(facts)})" if facts else ""
            lines.append(f"- **{s.where}**{tail}: {s.text}")
            lines.append(f"  - Why: {s.reason}.")
    return "\n".join(lines) + "\n"


TRIAGE_OPTIONS = (
    ("apply", "Apply the suggestions", "Record learnings and notes, archive the rest"),
    ("later", "Not yet", "I'll comment on the document first"),
    ("keep", "Leave memory as it is", "Change nothing"),
)


@dataclass
class TriageResult:
    suggestions: list[Suggestion]
    doc: str = ""
    card: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "suggestions": [s.to_dict() for s in self.suggestions],
            "doc": self.doc,
            "card": self.card,
            "note": self.note,
        }


def triage(conn: sqlite3.Connection, *, today: date | None = None) -> TriageResult:
    """Write the triage document and put the card asking to apply it on the deck."""
    from middle_manager import deck
    from middle_manager.command_center import docs

    today = today or datetime.now(UTC).date()
    found = suggestions(conn, today=today)
    result = TriageResult(found)
    if not found:
        result.note = "nothing to triage: no entries in the memory files or the to-do list"
        return result
    docs.add(
        conn,
        key=DOC_KEY,
        title="Memory triage",
        text=document(found, today=today),
        fmt="markdown",
        kind=docs.DOCUMENT,
    )
    result.doc = DOC_KEY
    counts = {c: sum(1 for s in found if s.cls == c) for c in CLASSES}
    body = (
        f"<p>I sorted {len(found)} entries from your memory files and to-do list: "
        f"{counts['learning']} lasting learning(s), {counts['note']} note(s) for work under "
        f"way, {counts['retire']} to retire and {counts['ask']} that need your call. Each one, "
        "with why, is in the document "
        f'<a href="/documents/{DOC_KEY}">Memory triage</a>.</p>'
        "<p>Applying moves the original text into an archive file next to each memory "
        "file and leaves a pointer. Nothing is deleted.</p>"
    )
    try:
        deck.add_card(
            conn,
            key=CARD_KEY,
            title=f"Apply the memory triage ({len(found)} entries)?",
            body=body,
            options=[deck.Option(v, label, d) for v, label, d in TRIAGE_OPTIONS],
            recommend="apply",
        )
        result.card = CARD_KEY
    except deck.CardError as exc:
        result.note = f"the card was not raised again: {exc}"
    return result


# --------------------------------------------------------------------------- #
# Applying
# --------------------------------------------------------------------------- #


@dataclass
class ApplyResult:
    learnings: list[int] = field(default_factory=list)
    notes: list[int] = field(default_factory=list)
    retired: int = 0
    todos_dropped: list[int] = field(default_factory=list)
    todos_moved: list[int] = field(default_factory=list)
    archives: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "learnings": self.learnings,
            "notes": self.notes,
            "retired": self.retired,
            "todos_dropped": self.todos_dropped,
            "todos_moved": self.todos_moved,
            "archives": self.archives,
            "kept": self.kept,
        }

    def summary(self) -> str:
        parts = [
            f"{len(self.learnings)} learning(s) and {len(self.notes)} note(s) recorded",
            f"{self.retired} entr(y/ies) retired to the archive",
            f"{len(self.todos_dropped)} to-do(s) dropped",
        ]
        if self.todos_moved:
            parts.append(f"{len(self.todos_moved)} to-do(s) moved into learnings or notes")
        if self.kept:
            parts.append(f"{len(self.kept)} left in place ({'; '.join(self.kept)})")
        return ", ".join(parts)


def _record(conn: sqlite3.Connection, s: Suggestion, today: date) -> tuple[str, int | None]:
    """Create the learning or note; returns (what happened, item id) or raises."""
    from middle_manager import memory_items

    why = f"triaged from {s.where} on {today.isoformat()}: {s.reason}"
    if s.cls == "learning":
        item_id = memory_items.add_learning(
            conn,
            s.text,
            scope=s.scope,
            source=s.source,
            why=why,
            quote=s.quote or None,
            evidence=s.evidence,
            created_at=(
                datetime.combine(date.fromisoformat(s.since), datetime.min.time(), UTC)
                if s.since
                else None
            ),
        )
        return "learning", item_id
    try:
        item_id = memory_items.add_note(
            conn, s.text, until=s.retire_when or "manual", scope=s.scope
        )
    except memory_items.MemoryItemError:
        item_id = memory_items.add_note(conn, s.text, until="manual", scope=s.scope)
    return "note", item_id


def _archive(
    path: Path, moved: list[tuple[Suggestion, str, int | None]], lines: list[str], today: date
) -> Path:
    archive = path.with_name(f"{path.stem}.archive.md")
    groups = {
        "learning": "Recorded as learnings (`mm learn list`)",
        "note": "Recorded as notes (`mm note list`)",
        "retire": "Retired",
    }
    out = [f"\n## Triaged on {today.isoformat()} by `mm memory triage`\n"]
    for cls, heading in groups.items():
        chosen = [m for m in moved if m[0].cls == cls]
        if not chosen:
            continue
        out.append(f"\n### {heading}\n")
        for s, _, item_id in chosen:
            tag = f"{cls} #{item_id}" if item_id is not None else s.reason
            out.append(f"\n<!-- line {s.line}: {tag} -->\n")
            out.extend(line + "\n" for line in lines[s.line - 1 : s.end])
    prior = (
        archive.read_text(encoding="utf-8")
        if archive.exists()
        else (f"# {path.name}: archive\n\nEntries moved out of {path.name}. Never loaded.\n")
    )
    archive.write_text(prior + "".join(out), encoding="utf-8")
    return archive


def _apply_file(
    conn: sqlite3.Connection,
    label: str,
    path: Path,
    found: list[Suggestion],
    result: ApplyResult,
    today: date,
) -> None:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    moved: list[tuple[Suggestion, str, int | None]] = []
    for s in found:
        if s.cls == "ask":  # the user's call: it stays where it is
            continue
        if s.cls == "retire":
            moved.append((s, "retire", None))
            result.retired += 1
            continue
        try:
            what, item_id = _record(conn, s, today)
        except Exception as exc:  # noqa: BLE001 - one entry that won't record stays put
            result.kept.append(f"{s.where}: {exc}")
            continue
        (result.learnings if what == "learning" else result.notes).append(int(item_id))
        moved.append((s, what, item_id))
    if not moved:
        return
    archive = _archive(path, moved, lines, today)
    result.archives.append((Path(label).parent / archive.name).as_posix())
    drop = {n for s, _, _ in moved for n in range(s.line, s.end + 1)}
    kept_lines = [line for n, line in enumerate(lines, start=1) if n not in drop]
    counts = {c: sum(1 for m in moved if m[0].cls == c) for c in CLASSES}
    pointer = (
        f"> On {today.isoformat()} `mm memory triage` moved {len(moved)} entries out of this "
        f"file ({counts['learning']} became learnings, {counts['note']} notes, "
        f"{counts['retire']} retired). Their original text is in {archive.name}."
    )
    at = next((i + 1 for i, line in enumerate(kept_lines) if _HEADING.match(line)), 0)
    kept_lines[at:at] = ["", pointer] if at else [pointer, ""]
    path.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")


def _learning_recorded_from(conn: sqlite3.Connection, s: Suggestion) -> bool:
    """Was a learning ever made from this entry? Its evidence says so.

    A to-do that waits on someone stays open after its learning is recorded, so a
    second apply would record the same learning again without this check. Any status
    counts: a learning the manager later superseded or retired was a deliberate change,
    and recording it again would bring a retired rule back.
    """
    cite = f"recorded in {s.label} line "
    rows = conn.execute(
        "SELECT evidence FROM memory_items WHERE kind = 'learning' AND evidence LIKE ?",
        (f"%{cite}%",),
    ).fetchall()
    for row in rows:
        try:
            cited = json.loads(row["evidence"] or "[]")
        except ValueError:
            continue
        if any(str(e).startswith(cite) for e in cited):
            return True
    return False


def apply(conn: sqlite3.Connection, *, today: date | None = None) -> ApplyResult:
    """Apply the suggestions to the files as they are now. Never deletes a file or a row."""
    today = today or datetime.now(UTC).date()
    facts, repos = _context(conn)
    result = ApplyResult()
    for label, path in memory_files():
        found = triage_suggestions(
            [(label, path.read_text(encoding="utf-8"))], facts=facts, repos=repos, today=today
        )
        if found:
            _apply_file(conn, label, path, found, result, today)
    open_todos = store.list_todos(conn, status="open")
    waiting = {int(r["id"]) for r in open_todos if r["blocked_on"]}
    todos = [(f"todo:{r['id']}", r["text"]) for r in open_todos]
    found = triage_suggestions(todos, facts=facts, repos=repos, today=today)
    for s in _age_todos(conn, found, today):
        todo_id = int(s.label[5:])
        if todo_id in waiting:
            # A to-do waiting on someone is closed by that answer, never by triage. A
            # lasting rule in its text is still recorded; the to-do stays open.
            if s.cls == "learning" and not _learning_recorded_from(conn, s):
                try:
                    _, item_id = _record(conn, s, today)
                except Exception as exc:  # noqa: BLE001 - one entry that won't record stays put
                    result.kept.append(f"{s.where}: {exc}")
                    continue
                result.learnings.append(int(item_id))
            continue
        if s.cls == "retire":
            store.update_todo(conn, todo_id, status="dropped", closed_reason=f"triage: {s.reason}")
            result.todos_dropped.append(todo_id)
        elif s.cls in ("learning", "note"):
            # The suggestion said it becomes a learning or a note: record it, then close
            # the to-do with a pointer to what it became, as a file entry is archived.
            try:
                what, item_id = _record(conn, s, today)
            except Exception as exc:  # noqa: BLE001 - one entry that won't record stays put
                result.kept.append(f"{s.where}: {exc}")
                continue
            (result.learnings if what == "learning" else result.notes).append(int(item_id))
            store.update_todo(
                conn, todo_id, status="dropped", closed_reason=f"triage: became {what} #{item_id}"
            )
            result.todos_moved.append(todo_id)
    return result


def render(found: list[Suggestion]) -> str:
    lines = []
    for cls in CLASSES:
        group = [s for s in found if s.cls == cls]
        lines.append(f"{CLASS_HEADINGS[cls]} ({len(group)}):")
        for s in group:
            extra = s.scope if cls == "learning" else (s.retire_when if cls == "note" else "")
            lines.append(f"  {s.where} [{s.rule}{', ' + extra if extra else ''}]: {s.text}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# The answer
# --------------------------------------------------------------------------- #


def _on_answer(conn: sqlite3.Connection, card: Any, outcome: Any) -> list[str] | None:
    if card.key != CARD_KEY or outcome.action != "answer" or outcome.answer != "apply":
        return None
    try:
        return [f"Applied the memory triage: {apply(conn).summary()}."]
    except Exception as exc:  # noqa: BLE001 - an answer hook must not raise
        return [
            f"Applying the memory triage failed ({exc}); run `mm memory triage --apply-suggested`."
        ]


def _register() -> None:
    from middle_manager import deck

    deck.register_answer_hook(_on_answer)


_register()
