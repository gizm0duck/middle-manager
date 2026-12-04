"""A regular sweep of memory: notes that are probably stale, learnings that disagree.

Notes retire themselves when their condition is met, and learnings hold until
something replaces them (issue #153). Neither catches everything. A note can
outlive its work without its condition saying so ("check the deploy until
task 41 lands" when task 41 was closed, not merged). Two learnings written
months apart can give different rules for the same situation, or a learning can
disagree with the runtime contract or a repository's own rules after either
changed. Measured on one long-running installation on 2026-12-03, a review of
its preferences found 11 notes that contradicted newer instructions or described
finished work, and nothing had flagged any of them.

So on a cadence (:data:`SWEEP_DAYS`, from the heartbeat) and whenever a
performance review is prepared, mm sweeps memory and puts what it finds on the
deck for the user to reconcile. It never retires anything on its own:

- likely-stale notes go on **one** batch card, retire preselected;
- each conflict goes on **its own** card, the manager's recommendation preselected.

Card keys are stable (``memory-sweep:stale:<date>``, ``memory-conflict:<a>-<b>``)
and the deck refuses a key the user already answered, so a conflict that was
settled is never raised again. Notes the user chose to keep are remembered with
the reason they were flagged, so the same finding does not come back next week.

The engines (:func:`stale_notes`, :func:`conflicting_learnings`) are pure
functions over plain :class:`Item` records and a :class:`Facts` object, so they
are tested without a database. The heuristics are deliberately narrow: a false
alarm costs the user's trust in every later card. Each threshold is a named
constant below.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from middle_manager.state import store

#: How often the heartbeat sweeps memory, at most.
SWEEP_DAYS = 7
#: A note created or renewed this long ago, and never loaded since, is probably stale.
STALE_DAYS = 30
#: Two items cover the same ground when this share of their words is shared ...
OVERLAP_THRESHOLD = 0.6
#: ... and at least this many content words are shared.
MIN_SHARED_WORDS = 4
#: Two learnings are about the same situation when they share this many content words.
CONFLICT_MIN_SHARED = 3
#: A learning is about the same situation as a sentence of a rule file when they
#: share this many content words. Higher than between learnings: rule files are long.
RULE_MIN_SHARED = 4
#: A rule sentence needs this many content words to be compared at all.
RULE_MIN_WORDS = 4
#: The most ranges of task ids read from one "tasks 4-9" phrase.
MAX_RANGE = 20

#: ``app_meta`` keys (see ``command_center/wake.py``).
LAST_SWEEP_KEY = "memory_sweep:last_at"
KEPT_KEY = "memory_sweep:kept"
CARD_ITEMS_PREFIX = "memory_sweep:card:"

STALE_PREFIX = "memory-sweep:stale:"
CONFLICT_PREFIX = "memory-conflict:"

#: Why a note was flagged, by code.
WORK_OVER, MISSING, COVERED, UNTOUCHED = "work-over", "missing", "covered", "untouched"


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class Item:
    """One note or learning, as the memory items table stores it."""

    id: int
    kind: str
    text: str
    scope: str = "installation"
    retire_when: str | None = None
    source: str | None = None
    why: str | None = None
    quote: str | None = None
    evidence: tuple[str, ...] = ()
    status: str = "active"
    created_at: str = ""
    updated_at: str = ""
    loaded_count: int = 0
    last_loaded_at: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> Item:
        data = dict(row)
        evidence = data.get("evidence") or ()
        if isinstance(evidence, str):
            try:
                evidence = json.loads(evidence)
            except ValueError:
                evidence = [evidence]
        if isinstance(evidence, str):
            evidence = [evidence]
        return cls(
            id=int(data["id"]),
            kind=str(data.get("kind") or "note"),
            text=str(data.get("text") or ""),
            scope=str(data.get("scope") or "installation"),
            retire_when=data.get("retire_when"),
            source=data.get("source"),
            why=data.get("why"),
            quote=data.get("quote"),
            evidence=tuple(str(e) for e in evidence or ()),
            status=str(data.get("status") or "active"),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            loaded_count=int(data.get("loaded_count") or 0),
            last_loaded_at=data.get("last_loaded_at"),
        )

    @property
    def date(self) -> str:
        return (self.created_at or "")[:10]

    def label(self) -> str:
        return f"{self.kind} #{self.id}"


#: ``work(kind, ref)`` answers whether a task, run, plan or pull request is over:
#: ``("over", why)``, ``("live", "")`` or ``("unknown", "")``.
WorkCheck = Callable[[str, str], tuple[str, str]]
#: ``exists(kind, value, scope)`` for ``kind`` ``path`` or ``command``: True,
#: False, or None when it can't tell.
ExistsCheck = Callable[[str, str, str], "bool | None"]


@dataclass
class Facts:
    """What the sweep may know about the world, as plain callables."""

    work: WorkCheck = lambda kind, ref: ("unknown", "")
    exists: ExistsCheck = lambda kind, value, scope: None
    #: Plan keys mm knows, so "plan <word>" in prose is read only for a real key.
    plan_keys: frozenset[str] = frozenset()
    now: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class Finding:
    """One reason a note is probably stale."""

    item: Item
    code: str
    reason: str
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item.id,
            "text": self.item.text,
            "code": self.code,
            "reason": self.reason,
            "evidence": self.evidence,
        }


@dataclass
class Side:
    """One side of a conflict: a learning, or a sentence from a rule file."""

    label: str
    text: str
    date: str = ""
    source: str = ""
    quote: str = ""
    scope: str = ""
    item_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "text": self.text,
            "date": self.date,
            "source": self.source,
            "quote": self.quote,
            "scope": self.scope,
            "item_id": self.item_id,
        }


@dataclass
class Conflict:
    """Two rules that look like they disagree about the same situation."""

    kind: str  # "learnings", "runtime" or "repo"
    first: Side
    second: Side
    reason: str
    shared: tuple[str, ...]
    recommend: str
    why_recommend: str

    @property
    def key(self) -> str:
        a = self.first.item_id
        if self.kind == "learnings":
            return f"{CONFLICT_PREFIX}{a}-{self.second.item_id}"
        digest = hashlib.sha1(self.second.text.encode()).hexdigest()[:8]
        where = re.sub(r"[^A-Za-z0-9._-]", "-", self.second.scope or self.kind)
        return f"{CONFLICT_PREFIX}{a}-{self.kind}-{where}-{digest}"[:128]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "first": self.first.to_dict(),
            "second": self.second.to_dict(),
            "reason": self.reason,
            "shared": list(self.shared),
            "recommend": self.recommend,
            "why_recommend": self.why_recommend,
        }


# --------------------------------------------------------------------------- #
# Words
# --------------------------------------------------------------------------- #

_STOP_WORDS = """
    a about after again all also am an and any are as at be been before being both but by
    can could did do does doing done each either else for from get gets got had has have
    having he her here hers him his how i if in into is it its itself just let lets like
    may me might more most my no nor not now of off on once one only or other our ours out
    over own per same she so some such than that the their theirs them then there these
    they this those through to too under until up upon us use used using very via was we
    were what when where which while who whom why will with within without would yet you
    your yours always never must should shall don't dont do-not doesn't isn't aren't won't
    can't cannot every each instead rather ever already still really
"""
_STOP = frozenset(_STOP_WORDS.split())
_WORD = re.compile(r"[a-z][a-z0-9'_-]*[a-z0-9]|[a-z]")
_URL = re.compile(r"https?://\S+")
_CODE = re.compile(r"`([^`\n]+)`")


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not word.endswith("ss"):
            word = word[: -len(suffix)]
            break
    if word.endswith("e") and len(word) > 3:
        word = word[:-1]
    return word


def words(text: str) -> set[str]:
    """The content words of ``text``: lowercased, stemmed, stop words and URLs dropped."""
    text = _URL.sub(" ", (text or "").lower()).replace("’", "'")
    out = set()
    for raw in _WORD.findall(text):
        raw = raw.strip("'-_")
        if len(raw) < 2 or raw in _STOP or raw.isdigit():
            continue
        out.add(_stem(raw.removesuffix("'s")))
    return out


def overlap(a: set[str], b: set[str]) -> float:
    """Shared words over the smaller set: how much of the shorter text the longer repeats."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


# Prohibitions and obligations: the two halves of "never X" against "always X".
# Descriptive negations ("it doesn't") are left out: they state facts, not rules.
_NEGATIVE = re.compile(
    r"\b(?:never|don'?t|do not|must not|mustn'?t|should not|shouldn'?t|"
    r"no longer|avoid|stop|refuse|forbidden)\b",
    re.I,
)
_POSITIVE = re.compile(r"\b(?:always|must|every time|by default|required|make sure)\b", re.I)


def polarity(text: str) -> int:
    """-1 for a prohibition, +1 for an obligation, 0 for neither or both."""
    neg = bool(_NEGATIVE.search(text.replace("’", "'")))
    pos = bool(_POSITIVE.search(_NEGATIVE.sub(" ", text.replace("’", "'"))))
    if neg and not pos:
        return -1
    if pos and not neg:
        return 1
    return 0


_UNITS = {
    "second": ("time", 1),
    "sec": ("time", 1),
    "minute": ("time", 60),
    "min": ("time", 60),
    "hour": ("time", 3600),
    "hr": ("time", 3600),
    "day": ("time", 86400),
    "week": ("time", 604800),
    "kb": ("size", 1_000),
    "mb": ("size", 1_000_000),
    "gb": ("size", 1_000_000_000),
    "token": ("tokens", 1),
    "percent": ("percent", 1),
    "%": ("percent", 1),
    "worker": ("workers", 1),
    "pr": ("prs", 1),
    "pull request": ("prs", 1),
}
_QUANTITY = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)\s*(?:[-–]|to)?\s*(\d[\d,]*(?:\.\d+)?)?\s*[- ]?"
    r"(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|kb|mb|gb|tokens?|percent|%|"
    r"workers?|prs|pull requests?)\b",
    re.I,
)


def quantities(text: str) -> dict[str, tuple[float, float]]:
    """``{dimension: (low, high)}`` for each quantity with a unit in ``text`` (first wins)."""
    out: dict[str, tuple[float, float]] = {}
    for low, high, unit in _QUANTITY.findall(text or ""):
        unit = unit.lower()
        base = unit if unit in _UNITS else unit.rstrip("s")
        if base not in _UNITS:
            continue
        dim, scale = _UNITS[base]
        a = float(low.replace(",", "")) * scale
        b = float(high.replace(",", "")) * scale if high else a
        out.setdefault(dim, (min(a, b), max(a, b)))
    return out


# --------------------------------------------------------------------------- #
# What a note names
# --------------------------------------------------------------------------- #

_TASKS = re.compile(r"\btasks?\s+#?(\d+(?:\s*(?:,|/|&|and|-|–|to)\s*#?\d+)*)", re.I)
_RUNS = re.compile(r"\bruns?\s+#?(\d+)\b", re.I)
_PLANS = re.compile(r"\bplan[\s:]+`?([A-Za-z0-9][A-Za-z0-9._-]*)`?", re.I)
_PR_URL = re.compile(r"https?://[^\s)>\]]+/pull(?:s|-requests)?/\d+")


def _task_ids(group: str) -> list[int]:
    ids: list[int] = []
    for part in re.split(r"\s*(?:,|/|&|and)\s*", group):
        span = re.split(r"\s*(?:-|–|to)\s*", part.replace("#", ""))
        nums = [int(n) for n in span if n.isdigit()]
        if len(nums) == 2 and 0 < nums[1] - nums[0] <= MAX_RANGE:
            ids.extend(range(nums[0], nums[1] + 1))
        else:
            ids.extend(nums)
    return ids


def work_refs(text: str, plan_keys: Iterable[str] = ()) -> list[tuple[str, str]]:
    """The tasks, runs, plans and pull requests ``text`` names, as ``(kind, ref)``."""
    refs: list[tuple[str, str]] = []
    keys = set(plan_keys)
    for match in _TASKS.finditer(text or ""):
        refs += [("task", str(i)) for i in _task_ids(match.group(1))]
    refs += [("run", m.group(1)) for m in _RUNS.finditer(text or "")]
    refs += [("plan", m.group(1)) for m in _PLANS.finditer(text or "") if m.group(1) in keys]
    refs += [("pr", m.group(0).rstrip(".,;:")) for m in _PR_URL.finditer(text or "")]
    return list(dict.fromkeys(refs))


def condition_ref(retire_when: str | None) -> tuple[str, str] | None:
    head, _, arg = (retire_when or "").partition(":")
    if head in ("task", "run", "plan", "pr") and arg:
        return head, arg
    return None


_PATH = re.compile(r"^(?:~/|\.{0,2}/)?(?:[\w.@-]+/)+[\w.@-]*$")
_BARE_PATH = re.compile(r"(?<![\w/:.-])((?:[\w-][\w.-]*/)+[\w-][\w.-]*\.[A-Za-z0-9]{1,6})\b")
_SCRIPT = re.compile(r"^(?:\./)?(?:bin|scripts)/[\w.-]+$")


def named_paths(text: str) -> list[str]:
    """File paths ``text`` names: in backticks with a slash, or bare with a slash and extension."""
    out: list[str] = []
    for span in _CODE.findall(text or ""):
        span = span.strip()
        if " " not in span and "/" in span and "://" not in span and _PATH.match(span):
            out.append(span)
    bare = _CODE.sub(" ", _URL.sub(" ", text or ""))
    out += [m.group(1) for m in _BARE_PATH.finditer(bare)]
    return list(dict.fromkeys(p for p in out if not _SCRIPT.match(p)))


def named_commands(text: str) -> list[str]:
    """``mm`` commands and repository scripts ``text`` names in backticks."""
    out: list[str] = []
    for span in _CODE.findall(text or ""):
        span = span.strip()
        head = span.split()[0] if span.split() else ""
        if head in ("mm", "./bin/mm", "bin/mm") and len(span.split()) > 1:
            out.append("mm " + " ".join(span.split()[1:]))
        elif _SCRIPT.match(head):
            out.append(head)
    return list(dict.fromkeys(out))


# --------------------------------------------------------------------------- #
# Engine: stale notes
# --------------------------------------------------------------------------- #


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _work_over(item: Item, facts: Facts) -> Finding | None:
    refs = work_refs(item.text, facts.plan_keys)
    cond = condition_ref(item.retire_when)
    if cond is not None and cond not in refs:
        refs.append(cond)
    if not refs:
        return None
    over: list[str] = []
    for kind, ref in refs:
        state, why = facts.work(kind, ref)
        if state == "live":
            return None
        if state == "over":
            over.append(why or f"{kind} {ref} is over")
    if not over:
        return None
    return Finding(item, WORK_OVER, "the work it is about has ended", over)


def _missing(item: Item, facts: Facts) -> Finding | None:
    gone: list[str] = []
    for path in named_paths(item.text):
        if facts.exists("path", path, item.scope) is False:
            gone.append(f"the file {path} no longer exists")
    for command in named_commands(item.text):
        if facts.exists("command", command, item.scope) is False:
            gone.append(f"the command `{command}` no longer exists")
    if not gone:
        return None
    return Finding(item, MISSING, "something it names no longer exists", gone)


def _covered(item: Item, items: list[Item]) -> Finding | None:
    mine = words(item.text)
    born = _parse_time(item.created_at)
    for other in items:
        if other.id == item.id or other.status != "active" or other.scope != item.scope:
            continue
        theirs = _parse_time(other.created_at)
        if born is None or theirs is None or theirs <= born:
            continue
        shared = mine & words(other.text)
        if len(shared) >= MIN_SHARED_WORDS and overlap(mine, words(other.text)) >= (
            OVERLAP_THRESHOLD
        ):
            return Finding(
                item,
                COVERED,
                "a newer item covers the same ground",
                [f"{other.label()} ({other.date}): {other.text}"],
            )
    return None


def _untouched(item: Item, facts: Facts) -> Finding | None:
    touched = _parse_time(item.updated_at) or _parse_time(item.created_at)
    if touched is None or facts.now - touched < timedelta(days=STALE_DAYS):
        return None
    loaded = _parse_time(item.last_loaded_at)
    if loaded is not None and loaded >= touched:
        return None
    if loaded is None and item.loaded_count > 0:
        return None
    days = (facts.now - touched).days
    return Finding(
        item,
        UNTOUCHED,
        "nobody has used it in a long time",
        [f"made or renewed {days} days ago ({touched.date().isoformat()}) and never loaded since"],
    )


def stale_notes(items: list[Item], facts: Facts) -> list[Finding]:
    """Every reason an active note looks out of date, one finding per (note, reason)."""
    out: list[Finding] = []
    for item in items:
        if item.kind != "note" or item.status != "active":
            continue
        for check in (
            lambda i: _work_over(i, facts),
            lambda i: _missing(i, facts),
            lambda i: _covered(i, items),
            lambda i: _untouched(i, facts),
        ):
            finding = check(item)
            if finding is not None:
                out.append(finding)
    return out


# --------------------------------------------------------------------------- #
# Engine: conflicting learnings
# --------------------------------------------------------------------------- #


def scopes_overlap(a: str, b: str) -> bool:
    return a == b or "installation" in (a, b)


#: Where one rule ends and the next begins inside a sentence: "never X; always Y".
_CLAUSE = re.compile(r"[;.!?]\s+|;|\s+(?:but|whereas|instead)\s+|\s+[\u2014\u2013-]\s+", re.I)


def clauses(text: str) -> list[str]:
    return [c.strip() for c in _CLAUSE.split(text or "") if c and c.strip()]


def _clash(a: str, b: str, shared: set[str]) -> str | None:
    pa, pb = polarity(a), polarity(b)
    if pa and pb and pa != pb:
        return f"one says never and the other says always, about {_subject(shared)}"
    qa, qb = quantities(a), quantities(b)
    for dim in sorted(set(qa) & set(qb)):
        (la, ha), (lb, hb) = qa[dim], qb[dim]
        if ha < lb or hb < la:
            return f"they give different numbers ({dim}) for {_subject(shared)}"
    return None


def disagreement(a: str, b: str, *, min_shared: int) -> tuple[str, tuple[str, ...]] | None:
    """Why two rule texts look like they disagree, and the words they share, or None.

    Compared clause by clause, so "never merge layer by layer; merge the whole stack"
    is two rules, and only a clause that shares ``min_shared`` content words with a
    clause on the other side, and says the opposite of it, counts.
    """
    best: tuple[str, set[str]] | None = None
    for ca in clauses(a):
        wa = words(ca)
        for cb in clauses(b):
            shared = wa & words(cb)
            if len(shared) < min_shared or (best is not None and len(shared) <= len(best[1])):
                continue
            reason = _clash(ca, cb, shared)
            if reason is not None:
                best = (reason, shared)
    if best is None:
        return None
    return best[0], tuple(sorted(best[1]))


def _subject(shared: set[str]) -> str:
    return "“" + " ".join(sorted(shared)[:6]) + "”"


def _side(item: Item) -> Side:
    return Side(
        label=f"Learning #{item.id}",
        text=item.text,
        date=item.date,
        source=item.source or "",
        quote=item.quote or "",
        scope=item.scope,
        item_id=item.id,
    )


_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z`*(\"“])")


_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def rule_sentences(text: str) -> list[str]:
    """A rule file split into statements, one per sentence, with markdown dropped.

    Wrapped lines are joined first: a paragraph or a bullet is one run of text
    until a blank line, a heading, a table row or the next bullet.
    """
    blocks: list[str] = []
    current: list[str] = []
    fenced = False

    def flush() -> None:
        if current:
            blocks.append(" ".join(current))
            current.clear()

    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced = not fenced
            flush()
            continue
        if fenced or not stripped or stripped.startswith(("#", "|", "<!--", ">")):
            flush()
            continue
        if _BULLET.match(line):
            flush()
            stripped = _BULLET.sub("", line).strip()
        current.append(stripped.replace("**", ""))
    flush()
    out = [s.strip() for block in blocks for s in _SENTENCE.split(block) if s.strip()]
    return [s for s in out if len(words(s)) >= RULE_MIN_WORDS]


def _rule_conflict(
    item: Item, sentences: list[str], *, kind: str, label: str, scope: str
) -> Conflict | None:
    best: tuple[int, str, str, tuple[str, ...]] | None = None
    for sentence in sentences:
        found = disagreement(item.text, sentence, min_shared=RULE_MIN_SHARED)
        if found and (best is None or len(found[1]) > best[0]):
            best = (len(found[1]), sentence, found[0], found[1])
    if best is None:
        return None
    _, sentence, reason, shared = best
    rule = Side(label=label, text=sentence, source=kind, scope=scope)
    if (item.source or "") == "correction":
        recommend, why = "keep_first", "the learning is the user's own correction"
    else:
        recommend = "keep_second"
        why = (
            "the runtime contract is current for every installation"
            if kind == "runtime"
            else "the repository's own rules govern work there"
        )
    return Conflict(kind, _side(item), rule, reason, shared, recommend, why)


def conflicting_learnings(
    items: list[Item],
    runtime_rules: str = "",
    repo_rules: dict[str, str] | None = None,
) -> list[Conflict]:
    """Pairs of active learnings, or a learning and a rule file, that look like they disagree.

    ``repo_rules`` maps a repository name to its rule files' text; a learning is
    compared with a repository's rules only when it is scoped to that repository.
    """
    learnings = sorted(
        (i for i in items if i.kind == "learning" and i.status == "active"),
        key=lambda i: (i.created_at, i.id),
    )
    out: list[Conflict] = []
    for n, older in enumerate(learnings):
        for newer in learnings[n + 1 :]:
            if not scopes_overlap(older.scope, newer.scope):
                continue
            found = disagreement(older.text, newer.text, min_shared=CONFLICT_MIN_SHARED)
            if found is None:
                continue
            if older.scope != newer.scope:
                recommend, why = "narrow", "they are scoped differently, so both can hold"
            else:
                recommend, why = "keep_second", "the newer one is the latest word"
            out.append(
                Conflict(
                    "learnings", _side(older), _side(newer), found[0], found[1], recommend, why
                )
            )
    runtime = rule_sentences(runtime_rules)
    repos = {name: rule_sentences(text) for name, text in (repo_rules or {}).items()}
    for item in learnings:
        if runtime:
            found = _rule_conflict(
                item, runtime, kind="runtime", label="The runtime contract", scope="runtime"
            )
            if found is not None:
                out.append(found)
        name = item.scope.removeprefix("repo:") if item.scope.startswith("repo:") else None
        if name and repos.get(name):
            found = _rule_conflict(
                item, repos[name], kind="repo", label=f"{name}'s own rules", scope=f"repo:{name}"
            )
            if found is not None:
                out.append(found)
    return out


# --------------------------------------------------------------------------- #
# Adapter: the memory items table
# --------------------------------------------------------------------------- #


def load_items(conn: sqlite3.Connection) -> list[Item]:
    """Every active note and learning, oldest first."""
    from middle_manager import memory_items

    rows = memory_items.list_items(conn, "note") + memory_items.list_items(conn, "learning")
    return sorted((Item.from_row(r) for r in rows), key=lambda i: (i.created_at, i.id))


def retire_item(conn: sqlite3.Connection, item_id: int, reason: str) -> str | None:
    """Retire one active note or learning into the archive; returns why it couldn't, or None."""
    from middle_manager import memory_items

    row = memory_items.get(conn, item_id)
    if row is None:
        return f"#{item_id} no longer exists"
    try:
        if row["kind"] == "note":
            memory_items.retire_note(conn, item_id, reason=reason)
        else:
            memory_items.retire_learning(conn, item_id, reason=reason)
    except memory_items.MemoryItemError as exc:
        return str(exc)
    return None


# --------------------------------------------------------------------------- #
# Facts from mm state
# --------------------------------------------------------------------------- #

_ROOT = Path(__file__).resolve().parents[2]


def _work_state(conn: sqlite3.Connection, kind: str, ref: str) -> tuple[str, str]:
    """Over, live or unknown, using the same checks that retire notes on the heartbeat.

    A reference mm has no record of is unknown, never over: a note's "task 12" may
    be another system's ticket.
    """
    from middle_manager import memory_items

    if kind == "task":
        if store.get_task(conn, int(ref)) is None:
            return "unknown", ""
        why = memory_items.task_over(conn, int(ref))
    elif kind == "run":
        if store.get_run(conn, int(ref)) is None:
            return "unknown", ""
        why = memory_items.run_over(conn, int(ref))
    elif kind == "plan":
        if conn.execute("SELECT 1 FROM plans WHERE key = ?", (ref,)).fetchone() is None:
            return "unknown", ""
        why = memory_items.plan_over(conn, ref)
    elif kind == "pr":
        why = memory_items.pr_over(conn, ref)
        return ("over", why) if why else ("unknown", "")
    else:
        return "unknown", ""
    return ("over", why) if why else ("live", "")


def _git_has(local_path: str, path: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", local_path, "cat-file", "-e", f"HEAD:{path.strip('/')}"],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _path_exists(conn: sqlite3.Connection, path: str, scope: str) -> bool | None:
    """Does ``path`` exist anywhere mm can see? None when nothing mm sees could hold it."""
    from middle_manager.paths import mm_home

    if path.startswith(("~", "/")):
        return Path(path).expanduser().exists()
    rel = path.removeprefix("./")
    first = rel.split("/", 1)[0]
    roots: list[tuple[str, bool]] = [(str(_ROOT), False), (str(mm_home()), False)]
    name = scope.removeprefix("repo:") if scope.startswith("repo:") else None
    for repo in conn.execute("SELECT name, local_path FROM repos").fetchall():
        if name is None or repo["name"] == name:
            roots.append((str(repo["local_path"]), True))
    plausible = False
    for root, is_git in roots:
        if not Path(root).exists():
            continue
        if (Path(root) / rel).exists():
            return True
        if is_git and _git_has(root, rel):
            return True
        if (Path(root) / first).exists() or (is_git and _git_has(root, first)):
            plausible = True
    return False if plausible else None


def _command_exists(command: str) -> bool | None:
    if not command.startswith("mm "):
        return (_ROOT / command.removeprefix("./")).exists()
    from middle_manager import cli

    parts = command.split()[1:]
    parser = cli.build_parser()
    for word in parts[:2]:
        if not re.fullmatch(r"[a-z][a-z-]*", word):
            return True
        subs = [a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction"]
        if not subs:
            return True
        choices = subs[0].choices
        if word not in choices:
            return False
        parser = choices[word]
    return True


def facts_from_state(conn: sqlite3.Connection, *, now: datetime | None = None) -> Facts:
    """Facts read from mm's tasks, runs, plans and delivery records, and the disk."""

    def work(kind: str, ref: str) -> tuple[str, str]:
        try:
            return _work_state(conn, kind, ref)
        except (ValueError, sqlite3.Error):
            return "unknown", ""

    def exists(kind: str, value: str, scope: str) -> bool | None:
        try:
            if kind == "path":
                return _path_exists(conn, value, scope)
            if kind == "command":
                return _command_exists(value)
        except (OSError, sqlite3.Error):
            return None
        return None

    keys = frozenset(r["key"] for r in conn.execute("SELECT key FROM plans").fetchall())
    return Facts(work=work, exists=exists, plan_keys=keys, now=now or datetime.now(UTC))


def runtime_rules_text() -> str:
    """The runtime contract every installation runs under."""
    path = _ROOT / "docs" / "manager-runtime.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def repo_rules_text(conn: sqlite3.Connection, names: Iterable[str]) -> dict[str, str]:
    """Each named repository's instruction files at the indexed blob, plus the manager's notes.

    Reads only ``instructions`` rule files (``AGENTS.md``, ``CLAUDE.md`` and the like)
    with ``git cat-file`` from the base clone, so it works on sparse and shallow
    clones and never touches the working tree.
    """
    out: dict[str, str] = {}
    git = shutil.which("git")
    for name in names:
        repo = conn.execute("SELECT id, local_path FROM repos WHERE name = ?", (name,)).fetchone()
        if repo is None:
            continue
        parts: list[str] = []
        rows = conn.execute(
            "SELECT path, kind, blob, note FROM repo_rule_files WHERE repo_id = ? "
            "AND removed_at IS NULL ORDER BY path",
            (repo["id"],),
        ).fetchall()
        for row in rows:
            if row["note"]:
                parts.append(str(row["note"]))
            if row["kind"] != "instructions" or git is None:
                continue
            proc = subprocess.run(
                [git, "-C", str(repo["local_path"]), "cat-file", "-p", str(row["blob"])],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            )
            if proc.returncode == 0:
                parts.append(proc.stdout)
        if parts:
            out[name] = "\n".join(parts)
    return out


# --------------------------------------------------------------------------- #
# Cards on the deck
# --------------------------------------------------------------------------- #

_e = html.escape


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    from middle_manager.command_center import wake

    return wake.get_meta(conn, key)


def _set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    from middle_manager.command_center import wake

    wake.set_meta(conn, key, value)


def kept(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Notes the user chose to keep, by id, with the reasons they were flagged for."""
    try:
        data = json.loads(_meta(conn, KEPT_KEY) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _remember_kept(conn: sqlite3.Connection, pairs: list[list[Any]]) -> None:
    data = kept(conn)
    for item_id, code in pairs:
        codes = data.setdefault(str(item_id), [])
        if code not in codes:
            codes.append(code)
    _set_meta(conn, KEPT_KEY, json.dumps(data, sort_keys=True))


def _stale_body(findings: list[Finding]) -> str:
    by_item: dict[int, list[Finding]] = {}
    for f in findings:
        by_item.setdefault(f.item.id, []).append(f)
    lis = []
    for item_id, group in by_item.items():
        item = group[0].item
        reasons = "".join(
            f"<li>{_e(f.reason)}: {_e('; '.join(f.evidence))}</li>" for f in group if f.evidence
        )
        lis.append(
            f"<li><strong>Note #{item_id}</strong> ({_e(item.date)}, {_e(item.scope)}): "
            f"{_e(item.text)}<ul>{reasons}</ul></li>"
        )
    return (
        f"<p>{len(by_item)} note(s) look out of date, even though their retire condition "
        "has not come true. Retiring archives them: they stop loading and stay searchable "
        "with <code>mm memory archive</code>.</p>"
        f"<ul>{''.join(lis)}</ul>"
    )


STALE_OPTIONS = (
    ("retire", "Retire them all", "Archive every note listed here"),
    ("keep", "Keep them all", "Leave them active and don't flag them for these reasons again"),
    ("later", "I'll decide one by one", "Leave them for now; retire any with mm note retire"),
)


def _side_cells(side: Side) -> str:
    facts = [x for x in (side.date, side.scope, side.source) if x]
    quote = f"<p><em>“{_e(side.quote)}”</em></p>" if side.quote else ""
    return (
        f"<td><strong>{_e(side.label)}</strong>"
        f'<p class="ads-muted">{_e(" · ".join(facts))}</p>'
        f"<p>{_e(side.text)}</p>{quote}</td>"
    )


def _conflict_body(c: Conflict) -> str:
    return (
        f"<p>These look like they give different rules for the same situation: "
        f"{_e(c.reason)}.</p>"
        f"<table><tr>{_side_cells(c.first)}{_side_cells(c.second)}</tr></table>"
        f"<p>My recommendation: {_e(c.why_recommend)}. Retiring both is an answer in "
        "your own words.</p>"
    )


def conflict_options(c: Conflict) -> list[tuple[str, str, str]]:
    first, second = c.first.label, c.second.label
    if c.kind == "learnings":
        keep_first = (f"Keep {first}", f"Retire {second}")
        keep_second = (f"Keep {second}", f"Retire {first}")
    else:
        keep_first = (f"Keep {first}", f"It holds here even though {second.lower()} differ")
        keep_second = (f"Follow {second.lower()}", f"Retire {first}")
    return [
        ("keep_first", *keep_first),
        ("keep_second", *keep_second),
        ("merge", "Merge them", "Write one new learning that replaces both"),
        ("narrow", "Narrow their scopes", "Keep both, each for the case it fits"),
    ]


def put_on_deck(
    conn: sqlite3.Connection,
    findings: list[Finding],
    conflicts: list[Conflict],
    *,
    now: datetime,
) -> tuple[list[str], list[str]]:
    """Add the stale batch card and one card per conflict. Returns (added keys, skipped)."""
    from middle_manager import deck

    added: list[str] = []
    skipped: list[str] = []
    if findings:
        key = f"{STALE_PREFIX}{now.date().isoformat()}"
        earlier = conn.execute(
            "SELECT key FROM cards WHERE key LIKE ? AND key != ? AND status IN ('open', "
            "'put_aside')",
            (STALE_PREFIX + "%", key),
        ).fetchall()
        for row in earlier:  # this week's card lists everything that is still stale
            deck.withdraw(conn, row["key"])
        try:
            deck.add_card(
                conn,
                key=key,
                title=f"Retire {len({f.item.id for f in findings})} note(s) that look out of date?",
                body=_stale_body(findings),
                options=[deck.Option(v, label, d) for v, label, d in STALE_OPTIONS],
                recommend="retire",
            )
            pairs = sorted({(f.item.id, f.code) for f in findings})
            _set_meta(conn, CARD_ITEMS_PREFIX + key, json.dumps([list(p) for p in pairs]))
            added.append(key)
        except deck.CardError as exc:
            skipped.append(f"{key}: {exc}")
    for c in conflicts:
        row = conn.execute("SELECT status FROM cards WHERE key = ?", (c.key,)).fetchone()
        if row is not None and row["status"] in deck.SETTLED:
            skipped.append(f"{c.key}: already {row['status']}")
            continue
        try:
            deck.add_card(
                conn,
                key=c.key,
                title=f"{c.first.label} and {c.second.label.lower()} disagree: which holds?",
                body=_conflict_body(c),
                options=[deck.Option(v, label, d) for v, label, d in conflict_options(c)],
                recommend=c.recommend,
            )
            _set_meta(conn, CARD_ITEMS_PREFIX + c.key, json.dumps(c.to_dict()))
            added.append(c.key)
        except deck.CardError as exc:
            skipped.append(f"{c.key}: {exc}")
    return added, skipped


# --------------------------------------------------------------------------- #
# The sweep
# --------------------------------------------------------------------------- #


@dataclass
class SweepResult:
    findings: list[Finding]
    conflicts: list[Conflict]
    cards: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    at: str = ""
    trigger: str = "manual"

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "trigger": self.trigger,
            "stale": [f.to_dict() for f in self.findings],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "cards": self.cards,
            "skipped": self.skipped,
        }


def _answered_conflict_keys(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT key FROM cards WHERE key LIKE ? AND status IN ('answered', 'declined')",
        (CONFLICT_PREFIX + "%",),
    ).fetchall()
    return {r["key"] for r in rows}


def sweep(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    trigger: str = "manual",
    facts: Facts | None = None,
    runtime_rules: str | None = None,
    repo_rules: dict[str, str] | None = None,
) -> SweepResult:
    """Sweep memory now; unless ``dry_run``, put the findings on the deck and record when."""
    now = now or datetime.now(UTC)
    items = load_items(conn)
    result = SweepResult([], [], at=now.isoformat(timespec="seconds"), trigger=trigger)
    if items:
        facts = facts or facts_from_state(conn, now=now)
        kept_codes = kept(conn)
        result.findings = [
            f for f in stale_notes(items, facts) if f.code not in kept_codes.get(str(f.item.id), [])
        ]
        learnings = [i for i in items if i.kind == "learning"]
        if learnings:
            if runtime_rules is None:
                runtime_rules = runtime_rules_text()
            if repo_rules is None:
                names = {i.scope[5:] for i in learnings if i.scope.startswith("repo:")}
                repo_rules = repo_rules_text(conn, sorted(names))
            answered = _answered_conflict_keys(conn)
            result.conflicts = [
                c
                for c in conflicting_learnings(items, runtime_rules, repo_rules)
                if c.key not in answered
            ]
    if not dry_run:
        result.cards, result.skipped = put_on_deck(conn, result.findings, result.conflicts, now=now)
        _set_meta(conn, LAST_SWEEP_KEY, result.at)
    return result


def due(conn: sqlite3.Connection, *, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    last = _parse_time(_meta(conn, LAST_SWEEP_KEY))
    return last is None or now - last >= timedelta(days=SWEEP_DAYS)


def maybe_sweep(
    conn: sqlite3.Connection, *, now: datetime | None = None, trigger: str = "heartbeat"
) -> list[str]:
    """The heartbeat's sweep: at most once every :data:`SWEEP_DAYS`. Returns news lines."""
    now = now or datetime.now(UTC)
    if not due(conn, now=now):
        return []
    result = sweep(conn, now=now, trigger=trigger)
    return news(result)


def news(result: SweepResult) -> list[str]:
    if not result.cards:
        return []
    stale = len({f.item.id for f in result.findings})
    parts = []
    if stale:
        parts.append(f"{stale} note(s) look stale")
    if result.conflicts:
        parts.append(f"{len(result.conflicts)} conflicting learning(s)")
    return [f"memory sweep: {', '.join(parts)}; on the deck ({len(result.cards)} card(s))"]


def render(result: SweepResult) -> str:
    lines = [f"memory sweep at {result.at} ({result.trigger})"]
    if not result.findings and not result.conflicts:
        lines.append("nothing looks stale and no learnings disagree")
    if result.findings:
        lines.append("probably stale notes:")
        for f in result.findings:
            lines.append(f"  note #{f.item.id}: {f.reason}: {'; '.join(f.evidence)}")
            lines.append(f"    {f.item.text}")
    if result.conflicts:
        lines.append("learnings that may disagree:")
        for c in result.conflicts:
            lines.append(f"  {c.key}: {c.reason}")
            lines.append(f"    {c.first.label} ({c.first.date}): {c.first.text}")
            lines.append(f"    {c.second.label} ({c.second.date or 'now'}): {c.second.text}")
            lines.append(f"    recommend {c.recommend}: {c.why_recommend}")
    for key in result.cards:
        lines.append(f"on the deck: {key}")
    for note in result.skipped:
        lines.append(f"not raised: {note}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #


def _card_items(conn: sqlite3.Connection, key: str) -> Any:
    try:
        return json.loads(_meta(conn, CARD_ITEMS_PREFIX + key) or "null")
    except ValueError:
        return None


def _on_answer(conn: sqlite3.Connection, card: Any, outcome: Any) -> list[str] | None:
    """Act on the user's answer to a sweep card. Never raises."""
    try:
        if outcome.action not in ("answer", "written", "decline"):
            return None
        if card.key.startswith(STALE_PREFIX):
            return _answer_stale(conn, card.key, outcome)
        if card.key.startswith(CONFLICT_PREFIX):
            return _answer_conflict(conn, card.key, outcome)
    except Exception as exc:  # noqa: BLE001 - an answer hook must not raise
        return [f"Acting on the memory card failed ({exc}); do it by hand."]
    return None


def _answer_stale(conn: sqlite3.Connection, key: str, outcome: Any) -> list[str]:
    pairs = _card_items(conn, key) or []
    ids = sorted({int(p[0]) for p in pairs})
    if outcome.action == "answer" and outcome.answer == "retire":
        failed = [
            why
            for i in ids
            if (why := retire_item(conn, i, f"memory sweep: the user retired it ({key})"))
        ]
        done = len(ids) - len(failed)
        extra = f" Not retired: {'; '.join(failed)}." if failed else ""
        return [f"Retired {done} note(s) into the archive.{extra}"]
    if outcome.action in ("decline",) or (outcome.action == "answer" and outcome.answer == "keep"):
        _remember_kept(conn, pairs)
        return ["They stay active, and won't be flagged for the same reasons again."]
    listed = ", ".join(f"#{i}" for i in ids)
    return [f"Go through notes {listed} with the user; retire each with `mm note retire <id>`."]


def _answer_conflict(conn: sqlite3.Connection, key: str, outcome: Any) -> list[str]:
    data = _card_items(conn, key) or {}
    first = (data.get("first") or {}).get("item_id")
    second = (data.get("second") or {}).get("item_id")
    reason = f"memory sweep: the user settled a conflict ({key})"
    if outcome.action == "answer" and outcome.answer == "keep_first" and second is not None:
        why = retire_item(conn, int(second), reason)
        return [why or f"Retired learning #{second}; #{first} holds."]
    if outcome.action == "answer" and outcome.answer == "keep_second" and first is not None:
        why = retire_item(conn, int(first), reason)
        return [why or f"Retired learning #{first}."]
    if outcome.action == "answer" and outcome.answer == "merge":
        return [
            f"Write the merged learning with `mm learn add ... --replaces {first}`, then retire "
            f"the other side ({second if second is not None else 'the rule needs no change'})."
        ]
    if outcome.action == "answer" and outcome.answer == "narrow":
        return [
            "Replace each learning with one scoped to the case it fits "
            "(`mm learn add ... --scope ... --replaces <id>`)."
        ]
    return ["Act on the user's words; this conflict won't be raised again."]


def _register() -> None:
    from middle_manager import deck

    deck.register_answer_hook(_on_answer)


_register()
