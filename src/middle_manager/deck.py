"""The deck: one standing page of every call waiting on the user.

Before the deck, each alignment was its own review page, and the other things
waiting on the user were scattered across ``mm status``, the todo board and the
chat. The deck gathers them: one page, built from mm state, one card per call,
shown one at a time (``deck_page.py`` renders it; ``deck_cli.py`` is the CLI).

Model
-----
A :class:`Card` is one call waiting on the user: a stable ``key``, a ``kind``, a
title, a body, and the options the user picks from (exactly one recommended; one
may be marked "as built today"). Every card also offers "Something else" (the
user's own words), Decline and Put aside.

Cards come from two places:

- **Authored** cards are the manager's, stored in the ``cards`` table with
  ``mm card add``. Adding the same key again while it is open revises it in place
  (``revision`` + 1, the replaced body kept in ``prior_body``); adding a key the
  user already answered is refused.
- **Derived** cards are computed from state that already waits on the user: a
  todo blocked on the user (``todo:<id>``) and an assessment awaiting alignment
  (``assessment:<id>``). Nothing is copied: when the user answers one, a row with
  the same key is written to ``cards`` as the record of that answer, and the card
  stays hidden until the underlying item changes again (its ``stamp``).

Extending: a new card kind
--------------------------
Two registries, so a later card kind touches neither the others nor this file's
logic:

- ``SOURCES`` (add with :func:`register_source`): a :class:`CardSource` has a
  ``name``, the key ``prefix`` it owns (``"todo:"``; ``None`` for the authored
  store), and ``collect(conn) -> list[Card]`` returning its open cards. A derived
  source sets ``Card.stamp`` so an answer hides the card until the item changes.
- ``KINDS`` (add with :func:`register_kind`): a :class:`CardKind` has the
  ``label``, ``body_html(card) -> str`` (the card body as HTML; anything
  not written in code must be escaped here, or cleaned with ``safe_html.clean``),
  ``next_step(card, outcome) -> str`` (the line ``mm deck answer`` prints: what the
  manager does next),
  ``authorable`` (whether ``mm card add --kind`` may create it), and optionally
  ``facts(card) -> list[str]`` (extra plain-text facts after the
  label) and ``css`` (rules its body needs, included
  in the page once).
- ``ANSWER_HOOKS`` (add with :func:`register_answer_hook`): called as
  ``hook(conn, card, outcome)`` after every answer is recorded, for a source whose
  answer has to change state (approving a plan records its chain). A hook returns
  extra lines for the next step, or nothing; it must not raise.

The merge card (``merge:<task_id>``, in :mod:`middle_manager.merge_card`) is a
kind and a source registered from outside this file, the way a later kind should be.

Order: a card whose task has a running worker comes first, then cards with choices
to pick from, then cards that need the user's own words; oldest first within each.
Put-aside cards come last.
"""

from __future__ import annotations

import html
import json
import re
import shlex
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from middle_manager import decisions, safe_html
from middle_manager.state import store

STATUSES = ("open", "answered", "put_aside", "declined", "withdrawn")
#: Statuses that still show on the deck.
SHOWN = ("open", "put_aside")
#: Statuses that settle a card: adding its key again is refused.
SETTLED = ("answered", "declined")
ACTIONS = ("answer", "written", "decline", "put_aside")
#: A task in one of these has a worker that is (or will be, once answered) running.
RUNNING_TASK_STATUSES = ("in_progress", "blocked")

MIN_OPTIONS = 2
MAX_OPTIONS = 4
_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class CardError(Exception):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass
class Option:
    value: str
    label: str
    description: str = ""
    recommended: bool = False
    as_built: bool = False
    #: How hard the choice is to take back, one of :data:`UNDO`, when the manager said.
    undo: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "label": self.label,
            "description": self.description,
            "recommended": self.recommended,
            "as_built": self.as_built,
            "undo": self.undo,
        }


#: What taking a choice back would be like, and the words the card uses.
UNDO = {"easy": "Easy to undo", "hard": "Hard to undo", "no": "Can't be undone"}
#: How sure a piece of evidence is, and the words the card uses.
EVIDENCE = {"verified": "Verified", "judgment": "My judgment", "unchecked": "Not checked"}
WHY_NOW_MAX = 40
MAX_EVIDENCE = 8


@dataclass(frozen=True)
class Evidence:
    """One thing a question rests on: how sure it is, where to see it, when it was checked."""

    kind: str
    text: str
    url: str = ""
    at: str = ""


@dataclass(frozen=True)
class Details:
    """What the manager knows about a question beyond its choices. Every part is optional."""

    why_now: str = ""
    holds_up: str = ""
    after: str = ""
    first: bool = False
    evidence: tuple[Evidence, ...] = ()

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def details_from(raw: str | None) -> Details:
    """Stored details, tolerant of anything that doesn't read as them."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return Details()
    if not isinstance(data, dict):
        return Details()
    evidence = []
    for e in data.get("evidence") or []:
        if isinstance(e, dict) and e.get("kind") in EVIDENCE and e.get("text"):
            names = ("kind", "text", "url", "at")
            evidence.append(Evidence(**{k: str(e.get(k) or "") for k in names}))
    words = {k: str(data.get(k) or "") for k in ("why_now", "holds_up", "after")}
    return Details(**words, first=data.get("first") is True, evidence=tuple(evidence))


def parse_evidence(spec: str, *, at: str) -> Evidence:
    """``kind|what it is|https://where`` (the address is optional)."""
    parts = [p.strip() for p in spec.split("|", 2)]
    if len(parts) < 2 or parts[0] not in EVIDENCE or not parts[1]:
        raise CardError(
            f"evidence is 'verified|judgment|unchecked', then '|text|url', got {spec!r}"
        )
    url = parts[2] if len(parts) > 2 else ""
    if url and not re.match(r"^https://[^\s]+$", url):
        raise CardError(f"an evidence address must be https://, got {url!r}")
    return Evidence(parts[0], parts[1], url, "" if parts[0] == "unchecked" else at)


@dataclass
class Card:
    key: str
    kind: str
    title: str
    body: str = ""
    options: list[Option] = field(default_factory=list)
    repo: str | None = None
    run_id: int | None = None
    task_id: int | None = None
    asked: str | None = None
    status: str = "open"
    revision: int = 1
    created_at: str = ""
    updated_at: str = ""
    #: Derived cards: when the underlying item last changed.
    stamp: str | None = None
    #: Kind-specific data for the body renderer (never trusted HTML).
    context: dict[str, Any] = field(default_factory=dict)
    blocks_worker: bool = False
    source: str = "authored"
    details: Details = field(default_factory=Details)

    def option(self, value: str) -> Option | None:
        return next((o for o in self.options if o.value == value), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "repo": self.repo,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "asked": self.asked,
            "revision": self.revision,
            "created_at": self.created_at,
            "blocks_worker": self.blocks_worker,
            "source": self.source,
            "options": [o.to_dict() for o in self.options],
        }


@dataclass
class Outcome:
    """What the user said about one card."""

    action: str
    answer: str | None = None
    label: str | None = None
    written: str | None = None
    note: str | None = None
    decision_id: int | None = None


# --------------------------------------------------------------------------- #
# Registries
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CardKind:
    name: str
    label: str
    body_html: Callable[[Card], str]
    next_step: Callable[[Card, Outcome], str]
    authorable: bool = False
    #: Extra facts after the kind label, as plain text (the page escapes them).
    facts: Callable[[Card], list[str]] | None = None
    #: Stylesheet rules the kind's body needs; the page includes each kind's once.
    css: str = ""


@dataclass(frozen=True)
class CardSource:
    name: str
    prefix: str | None
    collect: Callable[[sqlite3.Connection], list[Card]]


KINDS: dict[str, CardKind] = {}
SOURCES: list[CardSource] = []
ANSWER_HOOKS: list[Callable[[sqlite3.Connection, Card, Outcome], list[str] | None]] = []


def register_kind(kind: CardKind) -> CardKind:
    KINDS[kind.name] = kind
    return kind


def register_source(source: CardSource) -> CardSource:
    SOURCES[:] = [s for s in SOURCES if s.name != source.name] + [source]
    return source


def register_answer_hook(
    hook: Callable[[sqlite3.Connection, Card, Outcome], list[str] | None],
) -> None:
    if hook not in ANSWER_HOOKS:
        ANSWER_HOOKS.append(hook)


#: Where a long title can end: a sentence, a clause, a bracket.
_TITLE_END = re.compile(r"[.;:](?=\s)|\s(?=\()")
TITLE_MIN, TITLE_MAX = 24, 120


def heading(text: str) -> str:
    """A title short enough to scan: ``text`` itself, or its first clause.

    A to-do's text is often a whole note. The card shows this, and the note in full
    behind a disclosure, so nothing is lost and nothing is printed twice.
    """
    text = " ".join((text or "").split())
    if len(text) <= TITLE_MAX:
        return text
    for match in _TITLE_END.finditer(text):
        if match.start() > TITLE_MAX:
            break
        if match.start() >= TITLE_MIN:
            return text[: match.start()].rstrip()
    return text[:TITLE_MAX].rsplit(" ", 1)[0].rstrip(" ,;:(") + "…"


def kind_of(card: Card) -> CardKind:
    return KINDS.get(card.kind) or KINDS["decision"]


def _owned_prefix(key: str) -> str | None:
    for source in SOURCES:
        if source.prefix and key.startswith(source.prefix):
            return source.prefix
    return None


# --------------------------------------------------------------------------- #
# The authored store
# --------------------------------------------------------------------------- #


def _row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()


def _card_from_row(row: sqlite3.Row) -> Card:
    options = [Option(**o) for o in json.loads(row["options"] or "[]")]
    return Card(
        key=row["key"],
        kind=row["kind"],
        title=row["title"],
        body=row["body"] or "",
        options=options,
        repo=row["repo"],
        run_id=row["run_id"],
        task_id=row["task_id"],
        asked=row["asked"],
        status=row["status"],
        revision=row["revision"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        details=details_from(row["details"]),
    )


def parse_option(spec: str) -> Option:
    """``value|label|description`` (the description is optional)."""
    parts = [p.strip() for p in spec.split("|", 2)]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise CardError(f"an option is 'value|label|description', got {spec!r}")
    if not _VALUE.match(parts[0]):
        raise CardError(
            f"option value {parts[0]!r} must be a short word (letters, digits, . _ -) "
            "so the answer command is easy to type"
        )
    return Option(value=parts[0], label=parts[1], description=parts[2] if len(parts) > 2 else "")


def add_card(
    conn: sqlite3.Connection,
    *,
    key: str,
    title: str,
    options: list[Option],
    recommend: str,
    body: str = "",
    kind: str = "decision",
    as_built: str | None = None,
    repo: str | None = None,
    task_id: int | None = None,
    asked: str | None = None,
    details: Details | None = None,
) -> tuple[Card, bool]:
    """Create or revise an authored card. Returns the card and whether it was a revision."""
    key = key.strip()
    if not _KEY.match(key):
        raise CardError(f"card key {key!r} must be letters, digits and . _ : / -")
    if _owned_prefix(key):
        raise CardError(
            f"keys starting {_owned_prefix(key)!r} are derived from state; pick another"
        )
    spec = KINDS.get(kind)
    if spec is None or not spec.authorable:
        allowed = ", ".join(k.name for k in KINDS.values() if k.authorable)
        raise CardError(f"kind must be one of: {allowed}")
    title = title.strip()
    if not title:
        raise CardError("a card needs a title")
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise CardError(f"a card needs {MIN_OPTIONS}-{MAX_OPTIONS} options")
    values = [o.value for o in options]
    if len(set(values)) != len(values):
        raise CardError("option values must be distinct")
    if recommend not in values:
        raise CardError(f"--recommend {recommend!r} is not one of the options: {', '.join(values)}")
    if as_built is not None and as_built not in values:
        raise CardError(f"--as-built {as_built!r} is not one of the options: {', '.join(values)}")
    for option in options:
        option.recommended = option.value == recommend
        option.as_built = option.value == as_built
    run_id = None
    if task_id is not None:
        task = store.get_task(conn, task_id)
        if task is None:
            raise CardError(f"task {task_id} not found")
        run_id = task["run_id"]
        if repo is None and task["repo_id"] is not None:
            repo = next(
                (r["name"] for r in store.list_repos(conn) if r["id"] == task["repo_id"]), None
            )
    if repo is not None and store.get_repo(conn, repo) is None:
        raise CardError(
            f"repo {repo!r} is not registered; register it with `mm repo add <path-or-url>`, "
            "or leave out --repo"
        )

    details = details or Details()
    if len(details.why_now) > WHY_NOW_MAX:
        raise CardError(f"--why-now is one short phrase, at most {WHY_NOW_MAX} characters")
    if len(details.evidence) > MAX_EVIDENCE:
        raise CardError(f"at most {MAX_EVIDENCE} pieces of evidence")
    now = _now()
    opts = json.dumps([o.to_dict() for o in options])
    existing = _row(conn, key)
    revised = False
    if existing is None:
        conn.execute(
            """
            INSERT INTO cards (key, kind, title, body, options, repo, run_id, task_id, asked,
                               details, status, revision, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 1, ?, ?)
            """,
            (
                key,
                kind,
                title,
                body,
                opts,
                repo,
                run_id,
                task_id,
                asked,
                details.to_json(),
                now,
                now,
            ),
        )
    elif existing["status"] in SETTLED:
        said = existing["answer"] or existing["written"] or "-"
        raise CardError(
            f"card {key} was already {existing['status']} ({said}); a new question needs a new key"
        )
    else:
        revised = existing["status"] in SHOWN
        conn.execute(
            """
            UPDATE cards SET kind = ?, title = ?, body = ?, prior_body = ?, options = ?, repo = ?,
                run_id = ?, task_id = ?, asked = ?, details = ?, status = 'open',
                revision = revision + 1, updated_at = ?
            WHERE key = ?
            """,
            (
                kind,
                title,
                body,
                existing["body"],
                opts,
                repo,
                run_id,
                task_id,
                asked,
                details.to_json(),
                now,
                key,
            ),
        )
    conn.commit()
    card = _card_from_row(_row(conn, key))
    return card, revised


def withdraw(conn: sqlite3.Connection, key: str) -> None:
    """Take a card off the deck without an answer (the question went away)."""
    row = _row(conn, key)
    if row is not None and row["status"] in SETTLED:
        raise CardError(f"card {key} was already {row['status']}")
    if row is not None:
        conn.execute(
            "UPDATE cards SET status = 'withdrawn', updated_at = ? WHERE key = ?", (_now(), key)
        )
        conn.commit()
        return
    card = find(conn, key)
    if card is None:
        raise CardError(f"no open card {key}")
    _write_overlay(conn, card, status="withdrawn", outcome=None)


def _authored(conn: sqlite3.Connection) -> list[Card]:
    rows = conn.execute(
        "SELECT * FROM cards WHERE status IN ('open', 'put_aside') ORDER BY created_at, id"
    ).fetchall()
    return [_card_from_row(r) for r in rows if _owned_prefix(r["key"]) is None]


# --------------------------------------------------------------------------- #
# Derived sources
# --------------------------------------------------------------------------- #


def _repo_names(conn: sqlite3.Connection) -> dict[int, str]:
    return {r["id"]: r["name"] for r in store.list_repos(conn)}


def _todo_cards(conn: sqlite3.Connection) -> list[Card]:
    repos = _repo_names(conn)
    out = []
    for row in store.list_todos(conn, status="open"):
        blocked = (row["blocked_on"] or "").strip()
        if not blocked.startswith("user"):
            continue
        repo = None
        if row["task_id"] is not None:
            task = store.get_task(conn, row["task_id"])
            repo = repos.get(task["repo_id"]) if task is not None else None
        out.append(
            Card(
                key=f"todo:{row['id']}",
                kind="todo",
                title=row["text"],
                repo=repo,
                run_id=row["run_id"],
                task_id=row["task_id"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                stamp=row["updated_at"],
                context={"todo_id": row["id"], "waits_on": blocked.partition(":")[2].strip()},
                source="todo",
            )
        )
    return out


ASSESSMENT_OPTIONS = (
    ("approved", "Approve the plan", "Start the proposed experiments as written."),
    ("revised", "Approve with changes", "Say what to change in the note."),
    ("dismissed", "Dismiss it", "Run none of the experiments."),
)


def _assessment_cards(conn: sqlite3.Connection) -> list[Card]:
    rows = conn.execute(
        "SELECT * FROM assessment_cycles WHERE status = 'awaiting_user' ORDER BY id"
    ).fetchall()
    out = []
    for row in rows:
        actions = conn.execute(
            "SELECT description, target FROM improvement_actions WHERE assessment_id = ? "
            "ORDER BY id",
            (row["id"],),
        ).fetchall()
        when = row["completed_at"] or row["created_at"]
        out.append(
            Card(
                key=f"assessment:{row['id']}",
                kind="assessment",
                title="Approve the experiments from my latest performance review?",
                options=[
                    Option(value=v, label=label, description=d, recommended=v == "approved")
                    for v, label, d in ASSESSMENT_OPTIONS
                ],
                created_at=when,
                updated_at=when,
                stamp=when,
                context={
                    "assessment_id": row["id"],
                    "summary": row["summary"] or "",
                    "strengths": json.loads(row["strengths"] or "[]"),
                    "weaknesses": json.loads(row["weaknesses"] or "[]"),
                    "actions": [dict(a) for a in actions],
                },
                source="assessment",
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Kinds: body renderers and the next step after an answer
# --------------------------------------------------------------------------- #

_e = html.escape


def _said(outcome: Outcome) -> str:
    if outcome.action == "written":
        return f"in their own words: {outcome.written}"
    return f"“{outcome.label}” ({outcome.answer})"


def _note_tail(outcome: Outcome) -> str:
    return f" Their note: {outcome.note}" if outcome.note else ""


def _decision_body(card: Card) -> str:
    # Authored by the manager, but often quoting tickets and workers: formatting only.
    return safe_html.clean(card.body)


def _decision_next(card: Card, outcome: Outcome) -> str:
    if outcome.action == "put_aside":
        return f"Put aside: leave “{card.title}” for now; it stays on the deck, last."
    if outcome.action == "decline":
        return (
            f"The user declined “{card.title}”: do not pursue it, and ask again only if its "
            f"premise changes (decision #{outcome.decision_id}).{_note_tail(outcome)}"
        )
    task = f" Tell task {card.task_id}'s worker if it is waiting." if card.task_id else ""
    return (
        f"Go ahead with {_said(outcome)} for “{card.title}”; it is decision "
        f"#{outcome.decision_id}, so do not ask again.{task}{_note_tail(outcome)}"
    )


def _todo_body(card: Card) -> str:
    parts = []
    waits_on = card.context.get("waits_on")
    if waits_on:
        parts.append(f"<p>Waiting on you for: {_e(waits_on)}</p>")
    return "\n".join(parts)


def _todo_facts(card: Card) -> list[str]:
    return [f"to-do {int(card.context['todo_id'])}"]


def _todo_next(card: Card, outcome: Outcome) -> str:
    todo_id = card.context["todo_id"]
    if outcome.action == "put_aside":
        return f"Leave todo #{todo_id} waiting; its card stays on the deck, last."
    if outcome.action == "decline":
        return (
            f"The user declined todo #{todo_id}: drop it (`mm todo drop {todo_id}`) or "
            f"rethink it.{_note_tail(outcome)}"
        )
    return (
        f"Act on {_said(outcome)}, then `mm todo unblock {todo_id}` (or "
        f"`mm todo done {todo_id}`).{_note_tail(outcome)}"
    )


def _assessment_body(card: Card) -> str:
    ctx = card.context
    parts = []
    if ctx.get("summary"):
        parts.append(f"<p>{_e(ctx['summary'])}</p>")
    for heading, items in (
        ("Went well", ctx.get("strengths")),
        ("Fell short", ctx.get("weaknesses")),
    ):
        if items:
            lis = "".join(f"<li>{_e(str(i))}</li>" for i in items)
            parts.append(f'<p class="ads-eyebrow">{heading}</p><ul>{lis}</ul>')
    if ctx.get("actions"):
        lis = "".join(
            f"<li>{_e(a['description'])}"
            + (
                f' <span class="ads-muted">(target: {_e(a["target"])})</span>'
                if a.get("target")
                else ""
            )
            + "</li>"
            for a in ctx["actions"]
        )
        parts.append(f'<p class="ads-eyebrow">Proposed experiments</p><ul>{lis}</ul>')
    return "\n".join(parts)


def _assessment_next(card: Card, outcome: Outcome) -> str:
    cycle = card.context["assessment_id"]
    if outcome.action == "put_aside":
        return f"Leave assessment {cycle} awaiting alignment; its card stays on the deck, last."
    if outcome.action == "answer":
        decision = outcome.answer
        notes = outcome.note
    elif outcome.action == "written":
        decision = "revised"
        notes = " ".join(x for x in (outcome.written, outcome.note) if x)
    else:
        decision = "dismissed"
        notes = outcome.note
    cmd = f"mm assessment align {cycle} --decision {decision}"
    if notes:
        cmd += f" --notes {shlex.quote(notes)}"
    return f"Record it: `{cmd}`, then act on the aligned experiments."


register_kind(CardKind("decision", "Decision", _decision_body, _decision_next, authorable=True))
register_kind(CardKind("todo", "Waiting on you", _todo_body, _todo_next, facts=_todo_facts))
register_kind(CardKind("assessment", "Performance review", _assessment_body, _assessment_next))
register_source(CardSource("authored", None, _authored))
register_source(CardSource("todo", "todo:", _todo_cards))
register_source(CardSource("assessment", "assessment:", _assessment_cards))


# --------------------------------------------------------------------------- #
# Reading the deck
# --------------------------------------------------------------------------- #


def _overlaid(conn: sqlite3.Connection, card: Card) -> Card | None:
    """Apply the user's recorded answer to a derived card, or hide it."""
    row = _row(conn, card.key)
    if row is None or row["status"] == "open":
        return card
    answered = _parse(row["updated_at"])
    changed = _parse(card.stamp)
    if answered is not None and changed is not None and changed > answered:
        return card  # the item changed after the answer: it is a fresh call
    if row["status"] == "put_aside":
        card.status = "put_aside"
        return card
    return None


def _running_tasks(conn: sqlite3.Connection) -> set[int]:
    marks = ",".join("?" for _ in RUNNING_TASK_STATUSES)
    rows = conn.execute(
        f"SELECT id FROM tasks WHERE status IN ({marks})", RUNNING_TASK_STATUSES
    ).fetchall()
    return {int(r["id"]) for r in rows}


def open_cards(conn: sqlite3.Connection) -> list[Card]:
    """Every card on the deck, in the order the user should see them."""
    cards: list[Card] = []
    for source in SOURCES:
        for card in source.collect(conn):
            if source.prefix is not None:
                card = _overlaid(conn, card)
            if card is not None and card.status in SHOWN:
                cards.append(card)
    running = _running_tasks(conn)
    for card in cards:
        card.blocks_worker = card.task_id is not None and card.task_id in running
    epoch = datetime.min.replace(tzinfo=UTC)
    cards.sort(
        key=lambda c: (
            c.status == "put_aside",
            not c.blocks_worker,
            not c.details.first,
            not c.options,
            _parse(c.created_at) or epoch,
            c.key,
        )
    )
    return cards


def waiting_count(conn: sqlite3.Connection) -> int:
    """Cards that wait on the user (put-aside ones are on the deck but not waiting)."""
    return sum(1 for c in open_cards(conn) if c.status == "open")


def find(conn: sqlite3.Connection, key: str) -> Card | None:
    return next((c for c in open_cards(conn) if c.key == key), None)


# --------------------------------------------------------------------------- #
# Answering
# --------------------------------------------------------------------------- #


def _write_overlay(
    conn: sqlite3.Connection, card: Card, *, status: str, outcome: Outcome | None
) -> None:
    now = _now()
    o = outcome or Outcome(action="")
    answered_at = now if status in SETTLED else None
    if _row(conn, card.key) is None:
        conn.execute(
            """
            INSERT INTO cards (key, kind, title, body, options, repo, run_id, task_id, asked,
                               status, answer, written, note, decision_id, revision,
                               created_at, updated_at, answered_at)
            VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                card.key,
                card.kind,
                card.title,
                json.dumps([x.to_dict() for x in card.options]),
                card.repo,
                card.run_id,
                card.task_id,
                card.asked,
                status,
                o.answer,
                o.written,
                o.note,
                o.decision_id,
                card.created_at or now,
                now,
                answered_at,
            ),
        )
    else:
        conn.execute(
            """
            UPDATE cards SET status = ?, answer = ?, written = ?, note = ?, decision_id = ?,
                updated_at = ?, answered_at = ?
            WHERE key = ?
            """,
            (status, o.answer, o.written, o.note, o.decision_id, now, answered_at, card.key),
        )
    conn.commit()


def answer_revision(card: Card) -> str:
    """Which version of ``card`` the user saw: it changes whenever the card is revised.

    An authored card counts its revisions; a derived card (a plan, a merge, a to-do)
    changes when the item behind it does. The page sends it back with an answer, so
    an answer given to an older version is refused rather than applied to a newer one.
    """
    return f"{card.revision}:{card.stamp or card.updated_at or card.created_at}"


def _load_answer_hooks() -> None:
    """Register every module's answer hook, whichever entry point is answering.

    A hook registers when its module is imported. The app imports them all, but
    `mm deck answer` loads only this module, and before this a routine suggestion or
    map decision answered there ran no hook: "Never" was not remembered and "Create"
    scaffolded nothing. These modules import this one at their top, so they are
    loaded here, at answer time, rather than at the end of this module.
    """
    from middle_manager.command_center import maps, routines  # noqa: F401


class CardChanged(CardError):
    """The card was revised after the page that answered it was loaded."""


def answer(
    conn: sqlite3.Connection,
    key: str,
    *,
    action: str,
    value: str | None = None,
    written: str | None = None,
    note: str | None = None,
    revision: str | None = None,
) -> tuple[Card, Outcome, str]:
    """Record the user's answer on a card; return the card, the outcome and the next step.

    ``revision`` is what :func:`answer_revision` said when the user's page was drawn.
    Given and no longer current, the answer is refused with :class:`CardChanged`: the
    user answered a version of the question they are no longer being asked. The CLI
    passes none, because the manager answers what `mm deck list` shows now.
    """
    if action not in ACTIONS:
        raise CardError(f"action must be one of {ACTIONS}")
    card = find(conn, key)
    if card is None:
        row = _row(conn, key)
        if row is not None and row["status"] not in SHOWN:
            raise CardError(f"card {key} is already {row['status']}")
        raise CardError(f"no open card {key} (see `mm deck list`)")
    if revision is not None and revision != answer_revision(card):
        raise CardChanged(
            f"“{heading(card.title)}” changed after this page was loaded, so nothing was "
            "sent. Reload to see the new version, then answer it."
        )
    note = (note or "").strip() or None
    outcome = Outcome(action=action, note=note)
    if action == "answer":
        option = card.option(value or "")
        if option is None:
            values = ", ".join(o.value for o in card.options) or "none; use --written"
            raise CardError(f"{value!r} is not an option on {key} (options: {values})")
        outcome.answer, outcome.label = option.value, option.label
    elif action == "written":
        written = (written or "").strip()
        if not written:
            raise CardError("--written needs the user's words")
        outcome.written = written

    if action != "put_aside":
        said = {
            "answer": f"{outcome.label} ({outcome.answer})",
            "written": outcome.written,
            "decline": "declined",
        }[action]
        outcome.decision_id = decisions.record_decision(
            conn,
            question=card.title,
            answer=said,
            scope="task" if card.task_id is not None else "run",
            run_id=card.run_id,
            task_id=card.task_id,
            rationale=note,
            context=f"deck card {card.key}",
        )
    status = {
        "answer": "answered",
        "written": "answered",
        "decline": "declined",
        "put_aside": "put_aside",
    }[action]
    if card.source == "authored":
        conn.execute(
            """
            UPDATE cards SET status = ?, answer = ?, written = ?, note = ?, decision_id = ?,
                updated_at = ?, answered_at = ?
            WHERE key = ?
            """,
            (
                status,
                outcome.answer,
                outcome.written,
                note,
                outcome.decision_id,
                _now(),
                _now() if status in SETTLED else None,
                key,
            ),
        )
        conn.commit()
    else:
        _write_overlay(conn, card, status=status, outcome=outcome)
    next_step = kind_of(card).next_step(card, outcome)
    _load_answer_hooks()
    for hook in ANSWER_HOOKS:
        extra = hook(conn, card, outcome)
        if extra:
            next_step = " ".join([next_step, *extra])
    return card, outcome, next_step


# The merge card and the plan card register their own kinds and sources, and the
# memory sweep and triage their answer hooks; imported last so they can use everything above.
# Maps and routine suggestions register theirs too, but they import this module at
# their own top, so they are loaded when an answer lands (:func:`_load_answer_hooks`).
from middle_manager import memory_sweep, memory_triage, merge_card, plan_parts  # noqa: E402,F401,I001
