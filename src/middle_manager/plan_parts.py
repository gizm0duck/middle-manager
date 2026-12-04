"""A plan in parts: the user approves the whole chain once, and each part starts itself.

When the manager splits one piece of work into several pull requests, asking the
user to approve each part as it comes up turns one decision into many, and leaves
the later parts waiting on whoever remembers to start them. A plan in parts asks
once. ``mm plan add`` takes a JSON file of parts and steps only the user can do;
the deck shows it as one card (``plan:<key>``) with the start order drawn and
spelled out; approving it records the chain; and from then on every heartbeat
starts each part whose needs are met, through the same dispatch path a hand-run
``mm dispatch`` takes.

The file
--------
``parts``: each ``{id, title, goal, repo, brief?, review?, needs?, stack_on?}``.
``brief`` is a path (relative to the plan file) to a brief that passes
``mm brief lint``; it is copied under ``<MM_HOME>/plans/<key>/`` so later edits
to the source change nothing. A part that waits on another may leave its brief out:
the plan outlines it, and :func:`set_brief` (``mm plan brief``) gives it one when its
turn comes, so what the block below taught can go into it. ``review`` is ``normal``
(default) or ``careful``. ``needs`` lists ``{part, when}`` (``when`` is ``started``,
``plan_approved``, ``reviewed`` or ``merged``) and ``{step}``. ``stack_on`` names the
part whose branch this one builds on, in the same repository; with no explicit need on
that part it means ``reviewed``: the part starts once the one below has passed review,
because each pull request is a building block and the next one builds on it. Starting
alongside it (``started``) and waiting for a merge are both asked for, never implied.

``user_steps``: each ``{id, title, why, after?}``. A step is put to the user as an
ordinary deck card once the plan is approved, or once part ``after``'s plan is
approved; answering it "done" marks it done, and parts that need it wait for that.

Readiness
---------
- ``started``: the part's task exists and has a branch.
- ``plan_approved``: the part's task has an approved plan review (``mm review plan``).
- ``reviewed``: the part's worker has finished and its latest review approved it (or it
  has merged). Findings, or a worker back at work on it, hold the next part again.
- ``merged``: the part's task has a merge on record.
- ``{step}``: the step is done.

A part whose needs are met but that has no brief yet waits for one, and says so once.
Otherwise it is claimed (one dispatcher wins), dispatched with
``--strict`` so a brief that has started failing the lint is refused rather than
sent, and ``--stack-on`` the part below's task when stacked. A refused start
(an empty stack parent, no capacity) leaves the part ready, with the refusal
recorded, and the next heartbeat tries again. Nothing here merges anything.

A plan is not edited after approval: a new plan, added with ``--supersedes``,
takes over once it is approved, and the old one's waiting parts stop starting.
"""

from __future__ import annotations

import contextlib
import html
import io
import json
import re
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from middle_manager import brief_lint, deck
from middle_manager.paths import mm_home
from middle_manager.state import store

PREFIX = "plan:"
STEP_PREFIX = "plan-step:"
WHENS = ("started", "plan_approved", "reviewed", "merged")
REVIEWS = ("normal", "careful")
PLAN_STATUSES = ("proposed", "approved", "saved", "abandoned", "superseded")
PART_STATES = ("waiting", "ready", "starting", "dispatched", "done")
STEP_STATES = ("waiting", "asked", "done", "refused")
#: A claim older than this was left by a dispatcher that died mid-start.
STALE_CLAIM = timedelta(minutes=15)
#: The events whose ``said`` line the heartbeat relays, whichever process wrote them.
NEWS_KINDS = (
    "plan_part_done",
    "plan_step_asked",
    "plan_part_needs_brief",
    "plan_part_refused",
    "plan_part_unconfirmed",
    "plan_part_started",
)
#: A linked task in one of these is said as such, with the `mm resume` that continues it.
UNHEALTHY = ("failed", "needs_recovery", "worker_stopped", "blocked")


def _how_on(conn: sqlite3.Connection, task_id: int) -> str:
    """How an unhealthy task goes on: a blocked note is answered, never bare-resumed."""
    from middle_manager import turn_end

    if turn_end.pending_question(conn, task_id) is not None:
        return f'`mm answer {task_id} --answer "..."` answers what it is blocked on'
    task = store.get_task(conn, task_id)
    if task is not None and task["status"] == "blocked":
        return f"`mm resume {task_id} --message ...` says how to go on"
    return f"`mm resume {task_id}` continues it"


_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_PLAN_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_e = html.escape


class PlanError(Exception):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat()


# --------------------------------------------------------------------------- #
# The plan
# --------------------------------------------------------------------------- #


@dataclass
class Need:
    part: str | None = None
    step: str | None = None
    when: str | None = None
    #: Implied by ``stack_on`` rather than written in ``needs``.
    implied: bool = False

    def to_dict(self) -> dict[str, Any]:
        if self.step is not None:
            return {"step": self.step}
        return {"part": self.part, "when": self.when}


@dataclass
class Part:
    id: str
    title: str
    goal: str
    repo: str
    brief: str
    review: str = "normal"
    needs: list[Need] = field(default_factory=list)
    stack_on: str | None = None

    def part_needs(self) -> list[Need]:
        """The part needs, with the ``reviewed`` a stack implies when none is written."""
        out = [n for n in self.needs if n.part is not None]
        if self.stack_on and not any(n.part == self.stack_on for n in out):
            out.insert(0, Need(part=self.stack_on, when="reviewed", implied=True))
        return out

    def step_needs(self) -> list[str]:
        return [n.step for n in self.needs if n.step is not None]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "goal": self.goal,
            "repo": self.repo,
            "brief": self.brief,
            "review": self.review,
            "needs": [n.to_dict() for n in self.needs],
            "stack_on": self.stack_on,
        }


@dataclass
class Step:
    id: str
    title: str
    why: str
    after: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "why": self.why, "after": self.after}


@dataclass
class Plan:
    key: str
    title: str
    parts: list[Part]
    steps: list[Step] = field(default_factory=list)
    summary: str = ""

    def part(self, part_id: str) -> Part:
        return next(p for p in self.parts if p.id == part_id)

    def step(self, step_id: str) -> Step:
        return next(s for s in self.steps if s.id == step_id)

    def needers(self, step_id: str) -> list[Part]:
        return [p for p in self.parts if step_id in p.step_needs()]

    def to_spec(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "parts": [p.to_dict() for p in self.parts],
            "user_steps": [s.to_dict() for s in self.steps],
        }

    @classmethod
    def from_spec(cls, key: str, title: str, spec: dict[str, Any]) -> Plan:
        parts = [
            Part(
                id=p["id"],
                title=p["title"],
                goal=p["goal"],
                repo=p["repo"],
                brief=p["brief"],
                review=p.get("review") or "normal",
                needs=[
                    Need(step=n["step"]) if "step" in n else Need(part=n["part"], when=n["when"])
                    for n in p.get("needs") or []
                ],
                stack_on=p.get("stack_on"),
            )
            for p in spec["parts"]
        ]
        steps = [
            Step(id=s["id"], title=s["title"], why=s["why"], after=s.get("after"))
            for s in spec.get("user_steps") or []
        ]
        return cls(key=key, title=title, parts=parts, steps=steps, summary=spec.get("summary", ""))


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def _text(raw: dict, name: str, where: str, errors: list[str]) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{where} needs a non-empty {name!r}")
        return ""
    return value.strip()


def _ident(raw: dict, where: str, errors: list[str]) -> str:
    value = raw.get("id")
    if not isinstance(value, str) or not _ID.match(value):
        errors.append(
            f"{where} needs an 'id' of letters, digits, _ or - (at most 32), got {value!r}"
        )
        return ""
    return value


def _cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """One cycle in ``graph`` as a closed path of nodes, or None."""
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if state.get(nxt) == 1:
                return stack[stack.index(nxt) :] + [nxt]
            if nxt not in state:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in graph:
        if node not in state:
            found = visit(node)
            if found:
                return found
    return None


def _node_name(node: str) -> str:
    kind, _, ident = node.partition(":")
    return f"{kind} {ident}"


def _brief_problem(path: Path, name: str) -> str | None:
    """What is wrong with a part's brief, or None when it can be used."""
    if not path.is_file():
        return f"brief {name} does not exist (looked for {path})"
    findings = brief_lint.lint_brief(path.read_text(encoding="utf-8"))
    if not findings:
        return None
    return (
        f"brief {name} fails the brief lint ({len(findings)} finding(s)); fix it and add it "
        "again:\n" + "\n".join(f"    {f.render(name)}" for f in findings)
    )


def parse(
    raw: Any,
    *,
    key: str,
    title: str,
    base_dir: Path,
    repo_exists: Callable[[str], bool],
) -> Plan:
    """Validate a plan file's contents; raise :class:`PlanError` listing every problem.

    Brief paths come back resolved against ``base_dir``; nothing is copied here.
    """
    errors: list[str] = []
    if not _PLAN_KEY.match(key or ""):
        errors.append(f"--key {key!r} must be letters, digits and . _ - (at most 64)")
    if not (title or "").strip():
        errors.append("--title must say what the plan builds")
    if not isinstance(raw, dict):
        raise PlanError("the plan file must hold a JSON object with 'parts' (and 'user_steps')")
    raw_parts = raw.get("parts")
    if not isinstance(raw_parts, list) or not raw_parts:
        raise PlanError("the plan needs a non-empty 'parts' list")
    raw_steps = raw.get("user_steps") or []
    if not isinstance(raw_steps, list):
        raise PlanError("'user_steps' must be a list")

    steps: list[Step] = []
    seen_steps: set[str] = set()
    for i, rs in enumerate(raw_steps, 1):
        if not isinstance(rs, dict):
            errors.append(f"user step {i} must be an object")
            continue
        where = f"user step {rs.get('id') or i}"
        sid = _ident(rs, where, errors)
        if sid and sid in seen_steps:
            errors.append(f"two user steps have the id {sid!r}; give each its own")
        seen_steps.add(sid)
        after = rs.get("after")
        if after is not None and not isinstance(after, str):
            errors.append(f"{where}: 'after' must be a part id")
            after = None
        steps.append(
            Step(
                id=sid,
                title=_text(rs, "title", where, errors),
                why=_text(rs, "why", where, errors),
                after=after,
            )
        )

    parts: list[Part] = []
    seen_parts: set[str] = set()
    for i, rp in enumerate(raw_parts, 1):
        if not isinstance(rp, dict):
            errors.append(f"part {i} must be an object")
            continue
        where = f"part {rp.get('id') or i}"
        pid = _ident(rp, where, errors)
        if pid and pid in seen_parts:
            errors.append(f"two parts have the id {pid!r}; give each its own")
        seen_parts.add(pid)
        review = rp.get("review") or "normal"
        if review not in REVIEWS:
            errors.append(f"{where}: 'review' must be normal or careful, got {review!r}")
        repo = _text(rp, "repo", where, errors)
        if repo and not repo_exists(repo):
            errors.append(
                f"{where}: repo {repo!r} is not registered; register it with "
                "`mm repo add <path-or-url>` or name a registered one"
            )
        # A later part may be an outline: its brief comes when its turn does.
        later = bool(rp.get("stack_on")) or any(
            isinstance(n, dict) and "part" in n for n in rp.get("needs") or []
        )
        outline = later and not str(rp.get("brief") or "").strip()
        brief = "" if outline else _text(rp, "brief", where, errors)
        brief_path = (base_dir / brief).expanduser().resolve() if brief else None
        if brief_path is not None:
            wrong = _brief_problem(brief_path, brief)
            if wrong:
                errors.append(f"{where}: {wrong}")
        needs: list[Need] = []
        raw_needs = rp.get("needs") or []
        if not isinstance(raw_needs, list):
            errors.append(f"{where}: 'needs' must be a list")
            raw_needs = []
        for rn in raw_needs:
            if isinstance(rn, dict) and "step" in rn:
                needs.append(Need(step=str(rn["step"])))
            elif isinstance(rn, dict) and "part" in rn:
                when = rn.get("when")
                if when not in WHENS:
                    errors.append(
                        f"{where}: a need on part {rn['part']!r} needs 'when' of started, "
                        f"plan_approved, reviewed or merged, got {when!r}"
                    )
                needs.append(Need(part=str(rn["part"]), when=when))
            else:
                errors.append(
                    f"{where}: each need is {{'part': <id>, 'when': ...}} or {{'step': <id>}}, "
                    f"got {rn!r}"
                )
        stack_on = rp.get("stack_on")
        if stack_on is not None and not isinstance(stack_on, str):
            errors.append(f"{where}: 'stack_on' must be a part id")
            stack_on = None
        parts.append(
            Part(
                id=pid,
                title=_text(rp, "title", where, errors),
                goal=_text(rp, "goal", where, errors),
                repo=repo,
                brief=str(brief_path) if brief_path else "",
                review=review,
                needs=needs,
                stack_on=stack_on,
            )
        )

    by_id = {p.id: p for p in parts if p.id}
    for part in parts:
        for need in part.needs:
            if need.part is not None and need.part not in by_id:
                errors.append(
                    f"part {part.id} needs part {need.part!r}, which is not in the plan "
                    f"(parts: {', '.join(by_id)})"
                )
            if need.part is not None and need.part == part.id:
                errors.append(f"part {part.id} needs itself; drop that need")
            if need.step is not None and need.step not in seen_steps:
                known = ", ".join(s for s in seen_steps if s) or "none"
                errors.append(
                    f"part {part.id} needs step {need.step!r}, which is not in 'user_steps' "
                    f"(steps: {known})"
                )
        if part.stack_on is not None:
            below = by_id.get(part.stack_on)
            if below is None:
                errors.append(
                    f"part {part.id} is stacked on part {part.stack_on!r}, which is not in the plan"
                )
            elif below.id == part.id:
                errors.append(f"part {part.id} is stacked on itself; drop 'stack_on'")
            elif below.repo and part.repo and below.repo != part.repo:
                errors.append(
                    f"part {part.id} ({part.repo}) is stacked on part {below.id} "
                    f"({below.repo}); a stack stays in one repository, so use a need "
                    f"({{'part': '{below.id}', 'when': 'merged'}}) instead of 'stack_on'"
                )
    for step in steps:
        if step.after is not None and step.after not in by_id:
            errors.append(
                f"user step {step.id} comes after part {step.after!r}, which is not in the plan"
            )

    if not errors:
        graph: dict[str, list[str]] = {}
        for part in parts:
            graph[f"part:{part.id}"] = [f"part:{n.part}" for n in part.part_needs()] + [
                f"step:{s}" for s in part.step_needs()
            ]
        for step in steps:
            graph[f"step:{step.id}"] = [f"part:{step.after}"] if step.after else []
        cycle = _cycle(graph)
        if cycle:
            path = " → ".join(_node_name(n) for n in cycle)
            errors.append(
                f"the plan waits on itself: {path} (each waits on the next). Break the loop "
                "by dropping one of those needs"
            )
    if errors:
        raise PlanError("the plan was refused:\n" + "\n".join(f"  - {e}" for e in errors))
    return Plan(
        key=key,
        title=title.strip(),
        parts=parts,
        steps=steps,
        summary=str(raw.get("summary") or "").strip(),
    )


def order(plan: Plan) -> tuple[list[Part], dict[str, int]]:
    """Parts in dependency order (stable by declaration), and each part's column."""
    levels: dict[str, int] = {}

    def level(part: Part) -> int:
        if part.id not in levels:
            below = [level(plan.part(n.part)) + 1 for n in part.part_needs() if n.part]
            levels[part.id] = max(below, default=0)
        return levels[part.id]

    for part in plan.parts:
        level(part)
    position = {p.id: i for i, p in enumerate(plan.parts)}
    ordered = sorted(plan.parts, key=lambda p: (levels[p.id], position[p.id]))
    return ordered, levels


# --------------------------------------------------------------------------- #
# Plain words
# --------------------------------------------------------------------------- #


def _lcfirst(text: str) -> str:
    if len(text) > 1 and text[0].isupper() and text[1].islower():
        return text[0].lower() + text[1:]
    return text


def _ucfirst(text: str) -> str:
    return text[:1].upper() + text[1:]


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _need_phrase(part: Part, need: Need) -> str:
    if need.when == "started":
        if part.stack_on == need.part:
            return f"as soon as part {need.part} has a branch"
        return f"as soon as part {need.part} has started"
    if need.when == "plan_approved":
        return f"after part {need.part}'s plan is approved"
    if need.when == "reviewed":
        return f"after part {need.part} passes review"
    return f"after part {need.part} merges"


def starts_when(plan: Plan, part: Part) -> str:
    """One part's start condition, in a sentence the user can check."""
    needs = part.part_needs()
    if not needs:
        sentence = "Starts when you approve this plan"
    else:
        sentence = "Starts " + _join([_need_phrase(part, n) for n in needs])
    if part.stack_on:
        sentence += f"; built on part {part.stack_on}"
    sentence += "."
    steps = [_lcfirst(plan.step(s).title.rstrip(".")) for s in part.step_needs()]
    if steps:
        sentence += f" Also waits for you to {_join(steps)}."
    if not part.brief:
        sentence += " Outlined for now; its full brief is written when its turn comes."
    return sentence


def _ask_condition(step: Step) -> str:
    if step.after:
        return f"after part {step.after}'s plan is approved"
    return "as soon as you approve this plan"


def asked_when(plan: Plan, step: Step) -> str:
    text = f"I ask you for this {_ask_condition(step)}."
    needers = [f"part {p.id}" for p in plan.needers(step.id)]
    if needers:
        verb = "waits" if len(needers) == 1 else "wait"
        text += f" {_ucfirst(_join(needers))} {verb} for it."
    return text


def edge_label(part: Part, need: Need) -> str:
    stacked = part.stack_on == need.part
    if need.when == "started":
        return "stacked, starts with it" if stacked else "starts with it"
    if need.when == "plan_approved":
        return "stacked, after its plan is approved" if stacked else "after its plan is approved"
    if need.when == "reviewed":
        return "stacked, after review" if stacked else "after it passes review"
    return "stacked, after it merges" if stacked else "after it merges"


# --------------------------------------------------------------------------- #
# The start-order diagram
# --------------------------------------------------------------------------- #

NODE_W = {"wide": 200, "tall": 150}
NODE_H = {"wide": 58, "tall": 74}
STEP_H = {"wide": 44, "tall": 62}
PAD = 14
GAP_ACROSS = {"wide": 150, "tall": 16}  # between columns (wide) / side by side (tall)
GAP_ALONG = {"wide": 26, "tall": 64}  # between rows (wide) / between levels (tall)
TITLE_CHARS = {"wide": 26, "tall": 18}


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _wrap(text: str, n: int, max_lines: int) -> list[str]:
    """``text`` in lines of at most ``n`` characters; the last one clipped if it overflows."""
    lines: list[str] = []
    for word in text.split():
        if lines and len(lines[-1]) + 1 + len(word) <= n:
            lines[-1] += " " + word
        else:
            lines.append(word)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1 :])]
    return [_clip(line, n) for line in lines] or [""]


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", text)


def flow_svg(plan: Plan, orientation: str = "wide") -> str:
    """The start order as an inline SVG: parts as boxes, labeled edges, dashed steps.

    ``wide`` lays levels out left to right; ``tall`` top to bottom, for narrow
    screens (the page shows one or the other).
    """
    ordered, levels = order(plan)
    # Each level is one column (wide) or row (tall). A step sits in the column of
    # the first part that needs it, just before that part, so its dashed edge is
    # short and crosses nothing; a step no part needs sits after the part it follows.
    columns: dict[int, list[str]] = {}
    placed: set[str] = set()
    for part in ordered:
        col = columns.setdefault(levels[part.id], [])
        for sid in part.step_needs():
            if sid not in placed:
                col.append(f"step:{sid}")
                placed.add(sid)
        col.append(f"part:{part.id}")
    for step in plan.steps:
        if step.id not in placed:
            columns.setdefault(levels[step.after] if step.after else 0, []).append(
                f"step:{step.id}"
            )
    where: dict[str, tuple[int, int]] = {
        item: (lvl, slot) for lvl, items in columns.items() for slot, item in enumerate(items)
    }
    n_levels = max(columns) + 1
    n_slots = max(len(items) for items in columns.values())
    wide = orientation == "wide"
    across, along = GAP_ACROSS[orientation], GAP_ALONG[orientation]
    nw, nh, sh = NODE_W[orientation], NODE_H[orientation], STEP_H[orientation]
    chars, max_lines = TITLE_CHARS[orientation], (1 if wide else 2)

    def title_lines(x: float, y: float, text: str) -> str:
        return "".join(
            f'<text class="plan-flow__title" x="{x}" y="{y + i * 16}">{_e(line)}</text>'
            for i, line in enumerate(_wrap(text, chars, max_lines))
        )

    def box(item: str) -> tuple[float, float]:
        lvl, slot = where[item]
        if wide:
            return (PAD + lvl * (nw + across), PAD + slot * (nh + along))
        return (PAD + slot * (nw + across), PAD + lvl * (nh + along))

    def part_box(part_id: str) -> tuple[float, float]:
        return box(f"part:{part_id}")

    def step_box(step_id: str) -> tuple[float, float]:
        x, y = box(f"step:{step_id}")
        return x, y + (nh - sh) / 2

    if wide:
        width = 2 * PAD + n_levels * nw + (n_levels - 1) * across
        height = 2 * PAD + n_slots * nh + (n_slots - 1) * along
    else:
        width = 2 * PAD + n_slots * nw + (n_slots - 1) * across
        height = 2 * PAD + n_levels * nh + (n_levels - 1) * along
    marker = f"plan-arrow-{_slug(plan.key)}-{orientation}"

    edges: list[str] = []
    for part in ordered:
        x2, y2 = part_box(part.id)
        for need in part.part_needs():
            x1, y1 = part_box(need.part)
            if wide:
                sx, sy, ex, ey = x1 + nw, y1 + nh / 2, x2, y2 + nh / 2
                mid = (sx + ex) / 2
                d = f"M{sx},{sy} C{mid},{sy} {mid},{ey} {ex - 2},{ey}"
                lx, ly = mid, (sy + ey) / 2 - 7
            else:
                sx, sy, ex, ey = x1 + nw / 2, y1 + nh, x2 + nw / 2, y2
                mid = (sy + ey) / 2
                d = f"M{sx},{sy} C{sx},{mid} {ex},{mid} {ex},{ey - 2}"
                lx, ly = (sx + ex) / 2, mid + 4
            label = edge_label(part, need)
            kind = need.when or "started"
            edges.append(
                f'<g class="plan-flow__edge plan-flow__edge--{kind}" data-from="{_e(need.part)}" '
                f'data-to="{_e(part.id)}"><title>Part {_e(part.id)} {_e(label)} '
                f"(part {_e(need.part)})</title>"
                f'<path d="{d}" marker-end="url(#{marker})"/>'
                f'<text x="{lx}" y="{ly}" text-anchor="middle">{_e(label)}</text></g>'
            )
    for step in plan.steps:
        x1, y1 = step_box(step.id)
        for part in plan.needers(step.id):
            x2, y2 = part_box(part.id)
            if where[f"step:{step.id}"][0] == levels[part.id]:
                # Same column (wide) or row (tall): the step sits just before the part.
                if wide:
                    d = f"M{x1 + nw / 2},{y1 + sh} L{x2 + nw / 2},{y2 - 2}"
                else:
                    d = f"M{x1 + nw},{y1 + sh / 2} L{x2 - 2},{y2 + nh / 2}"
            elif wide:
                d = f"M{x1 + nw},{y1 + sh / 2} L{x2 - 2},{y2 + nh / 2}"
            else:
                d = f"M{x1 + nw / 2},{y1 + sh} L{x2 + nw / 2},{y2 - 2}"
            edges.append(
                f'<g class="plan-flow__edge plan-flow__edge--step" data-from="step:{_e(step.id)}" '
                f'data-to="{_e(part.id)}"><title>Part {_e(part.id)} waits for you to '
                f"{_e(_lcfirst(step.title))}</title>"
                f'<path d="{d}" marker-end="url(#{marker})"/></g>'
            )

    nodes: list[str] = []
    for part in ordered:
        x, y = part_box(part.id)
        title = f"Part {part.id}: {part.title}. {starts_when(plan, part)}"
        eyebrow = f"Part {part.id}" + (" · careful review" if part.review == "careful" else "")
        nodes.append(
            f'<g class="plan-flow__node plan-flow__node--{_e(part.review)}" tabindex="0" '
            f'role="img" aria-label="{_e(title)}" data-part="{_e(part.id)}">'
            f"<title>{_e(title)}</title>"
            f'<rect x="{x}" y="{y}" width="{nw}" height="{nh}" rx="6"/>'
            f'<text class="plan-flow__eyebrow" x="{x + 12}" y="{y + 21}">{_e(eyebrow)}</text>'
            + title_lines(x + 12, y + 41, part.title)
            + "</g>"
        )
    for step in plan.steps:
        x, y = step_box(step.id)
        title = f"Only you: {step.title}. {asked_when(plan, step)}"
        nodes.append(
            f'<g class="plan-flow__node plan-flow__node--step" tabindex="0" role="img" '
            f'aria-label="{_e(title)}" data-step="{_e(step.id)}"><title>{_e(title)}</title>'
            f'<rect x="{x}" y="{y}" width="{nw}" height="{sh}" rx="{sh / 2}"/>'
            f'<text class="plan-flow__eyebrow plan-flow__eyebrow--step" x="{x + 16}" '
            f'y="{y + 18}">Only you</text>' + title_lines(x + 16, y + 35, step.title) + "</g>"
        )
    return (
        f'<svg class="plan-flow__svg plan-flow__svg--{orientation}" viewBox="0 0 {width} {height}" '
        f'style="max-width: {width}px" '
        f'role="group" aria-label="Start order of the plan\'s parts" '
        f'preserveAspectRatio="xMinYMin meet">'
        f'<defs><marker id="{marker}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
        f'markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" '
        f'class="plan-flow__arrow"/></marker></defs>'
        f"{''.join(edges)}{''.join(nodes)}</svg>"
    )


# --------------------------------------------------------------------------- #
# The card
# --------------------------------------------------------------------------- #

PLAN_OPTIONS = (
    (
        "approve",
        "Approve and build",
        "Record the chain; each part starts by itself as soon as its condition is met.",
    ),
    ("later", "Save for later", "Keep the plan; nothing starts until it is put to you again."),
    ("abandon", "Abandon", "Drop the plan; none of its parts start."),
)
STEP_OPTIONS = (
    ("done", "It's done", "The parts waiting on this can start."),
    ("cannot", "I can't do this", "The parts that need it keep waiting; say what is in the way."),
)


def plan_body(plan: Plan) -> str:
    parts: list[str] = ['<div class="plan-card">']
    if plan.summary:
        parts.append(f"<p>{_e(plan.summary)}</p>")
    if plan.steps:
        items = "".join(
            f"<li><strong>{_e(s.title)}</strong>: {_e(s.why)} "
            f'<span class="plan-steps__when">{_e(asked_when(plan, s))}</span></li>'
            for s in plan.steps
        )
        parts.append(
            '<section class="ads-message ads-message--warning plan-steps" '
            'aria-label="Steps only you can do">'
            '<div class="ads-message__icon" aria-hidden="true">!</div>'
            '<div class="ads-message__body"><p class="ads-message__title">Steps only you can do'
            f"</p><ul>{items}</ul></div></section>"
        )
    parts.append(
        '<figure class="plan-flow">'
        + flow_svg(plan, "wide")
        + flow_svg(plan, "tall")
        + '<figcaption class="ads-subtlest ads-small">When each part starts. Solid arrows run '
        "from the part it waits on; dashed ones from a step only you can do.</figcaption>"
        "</figure>"
    )
    ordered, _levels = order(plan)
    rows = []
    for part in ordered:
        review = (
            '<span class="plan-review plan-review--careful">careful review</span>'
            if part.review == "careful"
            else '<span class="plan-review">normal review</span>'
        )
        rows.append(
            f'<li class="plan-strip__row" data-part="{_e(part.id)}">'
            f'<div class="plan-strip__head"><span class="plan-strip__id">Part {_e(part.id)}</span>'
            f" <strong>{_e(part.title)}</strong> {review}"
            f' <span class="plan-strip__repo">{_e(part.repo)}</span></div>'
            f'<p class="plan-strip__when">{_e(starts_when(plan, part))}</p>'
            f'<p class="plan-strip__goal">{_e(part.goal)}</p></li>'
        )
    for step in plan.steps:
        rows.append(
            f'<li class="plan-strip__row plan-strip__row--step" data-step="{_e(step.id)}">'
            '<div class="plan-strip__head"><span class="plan-strip__id">Only you</span>'
            f" <strong>{_e(step.title)}</strong></div>"
            f'<p class="plan-strip__when">{_e(asked_when(plan, step))}</p></li>'
        )
    parts.append(f'<ol class="plan-strip" aria-label="When each part starts">{"".join(rows)}</ol>')
    parts.append("</div>")
    return "\n".join(parts)


def _body(card: deck.Card) -> str:
    return plan_body(
        Plan.from_spec(card.context["key"], card.context["title"], card.context["spec"])
    )


def _facts(card: deck.Card) -> list[str]:
    spec = card.context["spec"]
    n, k = len(spec["parts"]), len(spec.get("user_steps") or [])
    out = [f"{n} part{'s' if n != 1 else ''}"]
    if k:
        out.append(f"{k} step{'s' if k != 1 else ''} for you")
    return out


def _next(card: deck.Card, outcome: deck.Outcome) -> str:
    key = card.context["key"]
    note = f" Their note: {outcome.note}" if outcome.note else ""
    if outcome.action == "put_aside":
        return f"Leave plan {key} on the deck; nothing starts.{note}"
    if outcome.action == "decline" or outcome.answer == "abandon":
        return f"The user abandoned plan {key}: none of its parts start.{note}"
    if outcome.action == "written":
        return (
            f"The user answered plan {key} in their own words: {outcome.written}. Nothing "
            f"starts. Revise it with `mm plan add --key {key}` (same key) and it comes back "
            f"to the deck.{note}"
        )
    if outcome.answer == "later":
        return (
            f"Plan {key} is saved for later; nothing starts. Adding it again with "
            f"`mm plan add --key {key}` puts it back on the deck.{note}"
        )
    return (
        f"The user approved plan {key} (decision #{outcome.decision_id}). Its parts start by "
        f"themselves as their conditions are met; `mm plan show {key}` says where each "
        f"stands, and `mm plan start-ready {key}` runs the same check now.{note}"
    )


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


def _plan_row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM plans WHERE key = ?", (key,)).fetchone()


def load(conn: sqlite3.Connection, key: str) -> tuple[sqlite3.Row, Plan]:
    row = _plan_row(conn, key)
    if row is None:
        raise PlanError(f"no plan {key!r} (see `mm plan list`)")
    return row, Plan.from_spec(row["key"], row["title"], json.loads(row["spec"]))


def add_plan(
    conn: sqlite3.Connection,
    *,
    key: str,
    title: str,
    file: Path,
    supersedes: str | None = None,
) -> tuple[Plan, bool]:
    """Validate the file, copy its briefs, and put the plan on the deck. Returns (plan, revised)."""
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PlanError(f"cannot read {file}: {exc}") from exc
    except ValueError as exc:
        raise PlanError(f"{file} is not valid JSON: {exc}") from exc
    plan = parse(
        raw,
        key=key,
        title=title,
        base_dir=file.expanduser().resolve().parent,
        repo_exists=lambda name: store.get_repo(conn, name) is not None,
    )
    existing = _plan_row(conn, key)
    if existing is not None and existing["status"] not in ("proposed", "saved"):
        raise PlanError(
            f"plan {key} is already {existing['status']}; an approved plan is not edited. Add "
            f"the new plan under a new key with `--supersedes {key}`"
        )
    if supersedes is not None:
        old = _plan_row(conn, supersedes)
        if old is None:
            raise PlanError(f"--supersedes {supersedes!r}: there is no such plan")
        if supersedes == key:
            raise PlanError("a plan cannot supersede itself")
    home = mm_home() / "plans" / key
    home.mkdir(parents=True, exist_ok=True)
    for part in plan.parts:
        if not part.brief:
            continue
        target = home / f"{part.id}.md"
        shutil.copyfile(part.brief, target)
        part.brief = str(target)
    spec = json.dumps(plan.to_spec())
    now = _now()
    if existing is None:
        conn.execute(
            "INSERT INTO plans (key, title, status, spec, supersedes, created_at, updated_at) "
            "VALUES (?, ?, 'proposed', ?, ?, ?, ?)",
            (key, plan.title, spec, supersedes, now, now),
        )
    else:
        conn.execute(
            "UPDATE plans SET title = ?, status = 'proposed', spec = ?, supersedes = ?, "
            "updated_at = ? WHERE key = ?",
            (plan.title, spec, supersedes, now, key),
        )
    conn.commit()
    return plan, existing is not None


def set_brief(conn: sqlite3.Connection, key: str, part_id: str, file: Path) -> Plan:
    """Give an outlined part its brief, or replace it, any time before the part starts."""
    row, plan = load(conn, key)
    if row["status"] not in ("proposed", "saved", "approved"):
        raise PlanError(f"plan {key} is {row['status']}; its parts take no more briefs")
    if part_id not in {p.id for p in plan.parts}:
        raise PlanError(
            f"plan {key} has no part {part_id!r} (parts: {', '.join(p.id for p in plan.parts)})"
        )
    prow = _parts(conn, int(row["id"])).get(part_id)
    if prow is not None and prow["state"] not in ("waiting", "ready"):
        raise PlanError(f"part {part_id} of plan {key} has already started; steer its worker")
    path = file.expanduser().resolve()
    wrong = _brief_problem(path, str(file))
    if wrong:
        raise PlanError(f"part {part_id}: {wrong}")
    home = mm_home() / "plans" / key
    home.mkdir(parents=True, exist_ok=True)
    target = home / f"{part_id}.md"
    if path != target.resolve():
        shutil.copyfile(path, target)
    plan.part(part_id).brief = str(target)
    # The outline the user approved is unchanged, so the plan is not put to them again.
    conn.execute("UPDATE plans SET spec = ? WHERE id = ?", (json.dumps(plan.to_spec()), row["id"]))
    conn.commit()
    if prow is not None:
        _set_part(conn, prow["id"], last_error=None)
    store.append_event(conn, kind="plan_part_briefed", payload={"plan": key, "part": part_id})
    return plan


def _plan_cards(conn: sqlite3.Connection) -> list[deck.Card]:
    rows = conn.execute("SELECT * FROM plans WHERE status = 'proposed' ORDER BY id").fetchall()
    cards = []
    for row in rows:
        spec = json.loads(row["spec"])
        repos = sorted({p["repo"] for p in spec["parts"]})
        cards.append(
            deck.Card(
                key=f"{PREFIX}{row['key']}",
                kind="plan",
                title=f"Approve the plan to {_lcfirst(row['title'])}?",
                options=[
                    deck.Option(value=v, label=label, description=d, recommended=v == "approve")
                    for v, label, d in PLAN_OPTIONS
                ],
                repo=repos[0] if len(repos) == 1 else None,
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                stamp=row["updated_at"],
                context={"key": row["key"], "title": row["title"], "spec": spec},
                source="plan",
            )
        )
    return cards


def approve(conn: sqlite3.Connection, key: str, *, decision_id: int | None = None) -> None:
    """Record the chain: the plan is approved and every part and step starts waiting."""
    row, plan = load(conn, key)
    if row["status"] == "approved":
        return
    now = _now()
    conn.execute(
        "UPDATE plans SET status = 'approved', approved_at = ?, updated_at = ?, decision_id = ? "
        "WHERE id = ?",
        (now, now, decision_id, row["id"]),
    )
    for i, part in enumerate(plan.parts):
        conn.execute(
            "INSERT OR IGNORE INTO plan_parts (plan_id, part, position, state, updated_at) "
            "VALUES (?, ?, ?, 'waiting', ?)",
            (row["id"], part.id, i, now),
        )
    for step in plan.steps:
        conn.execute(
            "INSERT OR IGNORE INTO plan_steps (plan_id, step, state, updated_at) "
            "VALUES (?, ?, 'waiting', ?)",
            (row["id"], step.id, now),
        )
    if row["supersedes"]:
        conn.execute(
            "UPDATE plans SET status = 'superseded', updated_at = ? WHERE key = ?",
            (now, row["supersedes"]),
        )
    conn.commit()
    store.append_event(
        conn,
        kind="plan_approved",
        payload={"plan": key, "parts": [p.id for p in plan.parts], "decision_id": decision_id},
    )


def _set_status(conn: sqlite3.Connection, key: str, status: str) -> None:
    conn.execute("UPDATE plans SET status = ?, updated_at = ? WHERE key = ?", (status, _now(), key))
    conn.commit()


def _parts(conn: sqlite3.Connection, plan_id: int) -> dict[str, sqlite3.Row]:
    rows = conn.execute("SELECT * FROM plan_parts WHERE plan_id = ?", (plan_id,)).fetchall()
    return {r["part"]: r for r in rows}


def _steps(conn: sqlite3.Connection, plan_id: int) -> dict[str, sqlite3.Row]:
    rows = conn.execute("SELECT * FROM plan_steps WHERE plan_id = ?", (plan_id,)).fetchall()
    return {r["step"]: r for r in rows}


def _set_step(conn: sqlite3.Connection, plan_id: int, step: str, **fields: Any) -> None:
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE plan_steps SET {cols} WHERE plan_id = ? AND step = ?",
        (*fields.values(), plan_id, step),
    )
    conn.commit()


def _set_part(conn: sqlite3.Connection, part_row_id: int, **fields: Any) -> None:
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE plan_parts SET {cols} WHERE id = ?", (*fields.values(), part_row_id))
    conn.commit()


# --------------------------------------------------------------------------- #
# Readiness
# --------------------------------------------------------------------------- #


def _plan_approved(conn: sqlite3.Connection, task_id: int) -> bool:
    """Is this task past its plan? The newest verdict on it says so, or its work passed.

    A plan counts as settled when the newest approval or ``--force-unreviewed`` is
    newer than the newest request for changes: a revision sent back holds what waits
    on it again, and going past an unreviewed plan releases it. Work that already
    passed review is past its plan whatever was recorded, which also covers a worker
    that never posted one.
    """
    ok = conn.execute(
        "SELECT MAX(created_at) AS at FROM ("
        "SELECT created_at FROM plan_reviews WHERE task_id = ? AND verdict = 'approved' "
        "UNION ALL SELECT created_at FROM events "
        "WHERE task_id = ? AND kind = 'plan_review_forced')",
        (task_id, task_id),
    ).fetchone()["at"]
    held = conn.execute(
        "SELECT MAX(created_at) AS at FROM plan_reviews "
        "WHERE task_id = ? AND verdict = 'changes_requested'",
        (task_id,),
    ).fetchone()["at"]
    if ok is not None and (held is None or ok > held):
        return True
    task = store.get_task(conn, task_id)
    return task is not None and _reviewed(conn, task)


def _reviewed(conn: sqlite3.Connection, task: sqlite3.Row) -> bool:
    """Has this task's finished work passed review? Not while its worker is back on it."""
    if task["merged_sha"]:
        return True
    if task["status"] not in ("worker_done", "delivered"):
        return False
    row = conn.execute(
        "SELECT verdict FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task["id"],)
    ).fetchone()
    return row is not None and row["verdict"] == "approved"


def needs_brief_text(plan: Plan, part: Part) -> str:
    return (
        f"part {part.id} can start once it has its brief: write it with what the block below "
        f"taught you, then `mm plan brief {plan.key} {part.id} --file <brief>`"
    )


def _task(conn: sqlite3.Connection, row: sqlite3.Row | None) -> sqlite3.Row | None:
    if row is None or row["task_id"] is None:
        return None
    return store.get_task(conn, int(row["task_id"]))


def need_met(
    conn: sqlite3.Connection,
    plan: Plan,
    part: Part,
    need: Need,
    parts: dict[str, sqlite3.Row],
    steps: dict[str, sqlite3.Row],
) -> str | None:
    """None when ``need`` is met; otherwise why it is not, in plain words."""
    if need.step is not None:
        step = plan.step(need.step)
        state = steps[need.step]["state"] if need.step in steps else "waiting"
        what = _lcfirst(step.title.rstrip("."))
        if state == "done":
            return None
        if state == "asked":
            return f"waits for you to {what} (on the deck now)"
        if state == "refused":
            return f"waits for you to {what}; you said you can't yet"
        return f"waits for you to {what} (not asked yet; I ask {_ask_condition(step)})"
    task = _task(conn, parts.get(need.part))
    label = f"part {need.part}"
    if task is None:
        return f"waits for {label}, which has not started yet"
    if need.when == "started":
        return None if task["branch"] else f"waits for {label} (task {task['id']}) to have a branch"
    if need.when == "plan_approved":
        if _plan_approved(conn, int(task["id"])):
            return None
        if not store.has_progress_phase(conn, int(task["id"]), "plan"):
            return (
                f"waits for {label}'s plan, but no plan was posted; this waits for the work "
                f"to pass review (task {task['id']}, {task['status']})"
            )
        return f"waits for {label}'s plan to be approved (task {task['id']}, {task['status']})"
    if need.when == "reviewed":
        if _reviewed(conn, task):
            return None
        return f"waits for {label} to pass review (task {task['id']}, {task['status']})"
    if task["merged_sha"]:
        return None
    return f"waits for {label} to merge (task {task['id']}, {task['status']})"


def waiting_on(
    conn: sqlite3.Connection,
    plan: Plan,
    part: Part,
    parts: dict[str, sqlite3.Row],
    steps: dict[str, sqlite3.Row],
) -> list[str]:
    reasons = []
    for need in [*part.part_needs(), *(Need(step=s) for s in part.step_needs())]:
        why = need_met(conn, plan, part, need, parts, steps)
        if why:
            reasons.append(why)
    return reasons


def _step_due(conn: sqlite3.Connection, step: Step, parts: dict[str, sqlite3.Row]) -> bool:
    if step.after is None:
        return True
    task = _task(conn, parts.get(step.after))
    return task is not None and _plan_approved(conn, int(task["id"]))


def step_card_key(plan_key: str, step_id: str) -> str:
    return f"{STEP_PREFIX}{plan_key}:{step_id}"


def _ask_step(conn: sqlite3.Connection, plan: Plan, plan_id: int, step: Step) -> str | None:
    """Put a due step on the deck; None when another caller asked it first."""
    key = step_card_key(plan.key, step.id)
    cur = conn.execute(
        "UPDATE plan_steps SET state = 'asked', card_key = ?, asked_at = ?, updated_at = ? "
        "WHERE plan_id = ? AND step = ? AND state = 'waiting'",
        (key, _now(), _now(), plan_id, step.id),
    )
    conn.commit()
    if cur.rowcount != 1:
        return None
    needers = plan.needers(step.id)
    waits = (
        f"<p>{_e(_join([f'Part {p.id} ({p.title})' for p in needers]))} "
        f"{'waits' if len(needers) == 1 else 'wait'} for this.</p>"
        if needers
        else ""
    )
    body = (
        f"<p>{_e(step.why)}</p>{waits}"
        f'<p class="ads-subtlest ads-small">A step only you can do, from the plan to '
        f"{_e(_lcfirst(plan.title))}.</p>"
    )
    repos = {p.repo for p in needers}
    deck.add_card(
        conn,
        key=key,
        title=step.title,
        body=body,
        options=[deck.Option(value=v, label=label, description=d) for v, label, d in STEP_OPTIONS],
        recommend="done",
        kind="decision",
        repo=repos.pop() if len(repos) == 1 else None,
    )
    said = f"asked you on the deck: {step.title} (plan {plan.key})"
    store.append_event(
        conn, kind="plan_step_asked", payload={"plan": plan.key, "step": step.id, "said": said}
    )
    return said


Dispatcher = Callable[..., tuple[bool, int | None, str]]


def dispatch_part(
    plan: Plan, part: Part, *, stack_on_task: int | None, run_id: int | None
) -> tuple[bool, int | None, str]:
    """Start ``part`` through ``mm dispatch`` itself: (ok, task id, what it printed).

    ``ok`` with no task id means no answer came (a timeout, a broken connection, an
    empty reply): the start may still be under way, so it is neither a refusal nor
    a start yet.
    """
    from middle_manager import cli

    argv = ["dispatch", "--repo", part.repo, "--title", part.title, "--brief", part.brief]
    argv.append("--strict")
    if stack_on_task is not None:
        argv += ["--stack-on", str(stack_on_task)]
    if run_id is not None:
        argv += ["--run-id", str(run_id)]
    args = cli.build_parser().parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    try:
        code, resp = cli.run_dispatch(args, out=out, err=err)
    except Exception as exc:  # noqa: BLE001 - a refused start is retried, never fatal
        return False, None, f"dispatch raised {type(exc).__name__}: {exc}"
    text = (err.getvalue() or out.getvalue()).strip() or f"exit {code}"
    if resp and resp.get("unknown"):
        return True, None, text
    if code != 0 or not resp:
        return False, None, text
    return True, int(resp["task_id"]), out.getvalue().strip()


def _claim(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> bool:
    stale = (now - STALE_CLAIM).isoformat()
    cur = conn.execute(
        "UPDATE plan_parts SET state = 'starting', claimed_at = ?, last_error = NULL, "
        "updated_at = ? WHERE id = ? AND (state IN ('waiting', 'ready') "
        "OR (state = 'starting' AND claimed_at < ?))",
        (now.isoformat(), now.isoformat(), row["id"], stale),
    )
    conn.commit()
    return cur.rowcount == 1


def _news(
    conn: sqlite3.Connection,
    said: list[str],
    text: str,
    *,
    kind: str,
    payload: dict[str, Any],
    run_id: int | None,
    task_id: int | None = None,
) -> None:
    """Say ``text`` once: as a line returned now and on the event the heartbeat reads."""
    store.append_event(
        conn, kind=kind, payload={**payload, "said": text}, run_id=run_id, task_id=task_id
    )
    said.append(text)


def news_since(
    conn: sqlite3.Connection, after_event_id: int, *, upto: int | None = None
) -> list[str]:
    """Every plan line said after ``after_event_id`` (through ``upto``), whichever process said it.

    The supervisor advances plans too; reading the events rather than one call's
    return value is what lets the heartbeat relay news the supervisor got to first.
    ``upto`` bounds the read to the events the heartbeat already counted, so a line
    landing between its two reads is said on the next tick, exactly once.
    """
    marks = ",".join("?" for _ in NEWS_KINDS)
    rows = conn.execute(
        f"SELECT payload FROM events WHERE id > ? AND id <= ? AND kind IN ({marks}) ORDER BY id",
        (after_event_id, upto if upto is not None else 2**62, *NEWS_KINDS),
    ).fetchall()
    lines = []
    for row in rows:
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            text = json.loads(row["payload"]).get("said")
            if text:
                lines.append(str(text))
    return lines


def _started_task(
    conn: sqlite3.Connection, plan_row: sqlite3.Row, part: Part
) -> sqlite3.Row | None:
    """A task already made for ``part`` that no part is linked to, if there is one.

    A start whose answer never came (a timeout, a broken connection, an empty reply)
    may still have made its task, so every start looks first. Candidates are live
    tasks in the part's repository made since the plan was approved. A task that
    recorded its brief file is this part's only if it is this part's brief; one
    that recorded none yet (the supervisor writes the row before it leases and the
    brief file after) is known by its title.
    """
    from middle_manager import prior_attempts
    from middle_manager.lifecycle import TERMINAL_STATUSES

    repo = store.get_repo(conn, part.repo)
    since = plan_row["approved_at"]
    if repo is None or not since:
        return None
    brief = prior_attempts._resolved(part.brief)
    marks = ",".join("?" for _ in TERMINAL_STATUSES)
    for task in conn.execute(
        "SELECT * FROM tasks WHERE repo_id = ? AND created_at >= ? "
        f"AND status NOT IN ({marks}) "
        "AND id NOT IN (SELECT task_id FROM plan_parts WHERE task_id IS NOT NULL) "
        "ORDER BY id",
        (repo["id"], since, *TERMINAL_STATUSES),
    ).fetchall():
        recorded = store.get_task_env(conn, int(task["id"]), prior_attempts.BRIEF_PATH_KEY)
        if (recorded == brief) if recorded else task["title"] == part.title:
            return task
    return None


def _move(
    conn: sqlite3.Connection,
    prow: sqlite3.Row,
    states: tuple[str, ...],
    *,
    claim: str | None = None,
    unless_note: str | None = None,
    **fields: Any,
) -> bool:
    """Change a part only if it is still where this caller left it; True if it did.

    The heartbeat and the supervisor both advance plans, so every change after a
    start is conditional, and only the caller whose change landed says anything.
    """
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    marks = ",".join("?" for _ in states)
    where = f"id = ? AND state IN ({marks})"
    args: list[Any] = [*fields.values(), prow["id"], *states]
    if claim is not None:
        where += " AND claimed_at = ?"
        args.append(claim)
    if unless_note is not None:
        where += " AND (last_error IS NULL OR last_error != ?)"
        args.append(unless_note)
    cur = conn.execute(f"UPDATE plan_parts SET {cols} WHERE {where}", args)
    conn.commit()
    return cur.rowcount == 1


def advance(
    conn: sqlite3.Connection,
    key: str | None = None,
    *,
    dispatcher: Dispatcher | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Start every part whose needs are met and ask every step that is due.

    Returns one line per thing that happened (a part started, a start refused for a
    new reason, a step put on the deck, a part done). The heartbeat and
    ``mm plan start-ready`` both run this; each line is also on its event, so the
    heartbeat relays what the supervisor's own call said (:func:`news_since`).

    A start the supervisor did not answer is unknown, not refused: the part keeps
    its claim, and later calls link it to the task the supervisor made. If none
    appears within :data:`STALE_CLAIM`, the part goes back to ready, said once.
    """
    dispatcher = dispatcher or dispatch_part
    now = now or datetime.now(UTC)
    if key is not None:
        rows = [load(conn, key)[0]]
    else:
        rows = conn.execute("SELECT * FROM plans WHERE status = 'approved' ORDER BY id").fetchall()
    said: list[str] = []
    for row in rows:
        if row["status"] != "approved":
            continue
        plan = Plan.from_spec(row["key"], row["title"], json.loads(row["spec"]))
        plan_id = int(row["id"])
        run_id = row["run_id"]
        for part in plan.parts:
            prow = _parts(conn, plan_id).get(part.id)
            task = _task(conn, prow)
            if (
                prow is not None
                and prow["state"] == "dispatched"
                and task
                and task["merged_sha"]
                and _move(conn, prow, ("dispatched",), state="done", done_at=now.isoformat())
            ):
                _news(
                    conn,
                    said,
                    f"plan {plan.key}: part {part.id} merged",
                    kind="plan_part_done",
                    payload={"plan": plan.key, "part": part.id},
                    run_id=run_id,
                    task_id=int(task["id"]),
                )
        for step in plan.steps:
            srow = _steps(conn, plan_id).get(step.id)
            waiting = srow is not None and srow["state"] == "waiting"
            if waiting and _step_due(conn, step, _parts(conn, plan_id)):
                asked = _ask_step(conn, plan, plan_id, step)
                if asked is not None:
                    said.append(asked)
        ordered, _levels = order(plan)
        for part in ordered:
            parts, steps = _parts(conn, plan_id), _steps(conn, plan_id)
            prow = parts.get(part.id)
            if prow is None or prow["state"] in ("dispatched", "done"):
                continue
            below = _task(conn, parts.get(part.stack_on)) if part.stack_on else None
            # Before any start: a task an earlier start made, whose answer never came,
            # is linked rather than started a second time. A live claim with no note
            # belongs to its claimer, who is inside `mm dispatch` and reports how it ends.
            stale = (now - STALE_CLAIM).isoformat()
            live_claim = (
                prow["state"] == "starting"
                and not prow["last_error"]
                and (prow["claimed_at"] or "") >= stale
            )
            if prow["state"] in ("ready", "starting") and not live_claim:
                made = _started_task(conn, row, part)
                if made is not None:
                    run_id = _record_start(
                        conn, said, plan, plan_id, part, prow, int(made["id"]), below, run_id, now
                    )
                    continue
            # A claim with a note on it is a start the supervisor never answered
            # (a fresh claim clears the note).
            if prow["state"] == "starting" and prow["last_error"]:
                if prow["claimed_at"] >= stale:
                    continue
                text = (
                    f"part {part.id}'s start was never confirmed and no task appeared within "
                    f"{int(STALE_CLAIM.total_seconds() // 60)} minutes; it is ready again"
                )
                if _move(
                    conn,
                    prow,
                    ("starting",),
                    claim=prow["claimed_at"],
                    state="ready",
                    last_error=text,
                    claimed_at=None,
                ):
                    _news(
                        conn,
                        said,
                        f"plan {plan.key}: {text}",
                        kind="plan_part_refused",
                        payload={"plan": plan.key, "part": part.id, "error": text},
                        run_id=run_id,
                    )
                continue
            if waiting_on(conn, plan, part, parts, steps):
                continue
            if not part.brief:
                text = needs_brief_text(plan, part)
                if prow["last_error"] != text and _move(
                    conn,
                    prow,
                    ("waiting", "ready"),
                    unless_note=text,
                    state="ready",
                    last_error=text,
                ):
                    _news(
                        conn,
                        said,
                        f"plan {plan.key}: {text}",
                        kind="plan_part_needs_brief",
                        payload={"plan": plan.key, "part": part.id},
                        run_id=run_id,
                    )
                continue
            if not _claim(conn, prow, now):
                continue
            ok, task_id, text = dispatcher(
                plan,
                part,
                stack_on_task=int(below["id"]) if below is not None else None,
                run_id=run_id,
            )
            claim = now.isoformat()
            if ok and task_id is None:
                # Unknown, not refused: keep the claim so nothing starts it twice.
                if _move(conn, prow, ("starting",), claim=claim, last_error=text or "no answer"):
                    _news(
                        conn,
                        said,
                        f"plan {plan.key}: part {part.id}'s start was not confirmed; "
                        "I link it to its task once the supervisor has made one, and do not "
                        "start it again meanwhile",
                        kind="plan_part_unconfirmed",
                        payload={"plan": plan.key, "part": part.id, "error": text},
                        run_id=run_id,
                    )
                continue
            if not ok or task_id is None:
                first = prow["last_error"] != text
                moved = _move(
                    conn,
                    prow,
                    ("starting",),
                    claim=claim,
                    state="ready",
                    last_error=text,
                    claimed_at=None,
                )
                if moved and first:
                    _news(
                        conn,
                        said,
                        f"plan {plan.key}: part {part.id} is ready but its start was refused: "
                        + text.splitlines()[0],
                        kind="plan_part_refused",
                        payload={"plan": plan.key, "part": part.id, "error": text},
                        run_id=run_id,
                    )
                elif not moved:
                    _say_lost_refusal(conn, said, plan, part, prow, text, run_id)
                continue
            run_id = _record_start(
                conn, said, plan, plan_id, part, prow, task_id, below, run_id, now
            )
    return said


def _say_lost_refusal(
    conn: sqlite3.Connection,
    said: list[str],
    plan: Plan,
    part: Part,
    prow: sqlite3.Row,
    text: str,
    run_id: int | None,
) -> None:
    """A refused start whose part another caller already linked: say it if it went badly.

    Only a claim that went stale can be linked under its claimer, so this is rare;
    the linker announced the start, and without this nobody would say it failed.
    """
    now_row = conn.execute("SELECT * FROM plan_parts WHERE id = ?", (prow["id"],)).fetchone()
    task = _task(conn, now_row)
    if task is None or task["status"] not in UNHEALTHY:
        return
    tid = int(task["id"])
    _news(
        conn,
        said,
        f"plan {plan.key}: part {part.id}'s start was refused after it was linked to task "
        f"{tid}, which is {task['status']}: {_how_on(conn, tid)} (" + text.splitlines()[0] + ")",
        kind="plan_part_refused",
        payload={"plan": plan.key, "part": part.id, "error": text, "task_id": tid},
        run_id=run_id,
        task_id=tid,
    )


def _record_start(
    conn: sqlite3.Connection,
    said: list[str],
    plan: Plan,
    plan_id: int,
    part: Part,
    prow: sqlite3.Row,
    task_id: int,
    below: sqlite3.Row | None,
    run_id: int | None,
    now: datetime,
) -> int | None:
    """Link ``part`` to its started task and say so; returns the plan's run id.

    Only the caller whose link lands says anything, so a part the heartbeat and the
    supervisor both reach is announced once.
    """
    if not _move(
        conn,
        prow,
        ("ready", "starting"),
        state="dispatched",
        task_id=task_id,
        last_error=None,
        started_at=now.isoformat(),
    ):
        return run_id
    task = store.get_task(conn, task_id)
    if run_id is None and task is not None:
        run_id = task["run_id"]
        conn.execute("UPDATE plans SET run_id = ? WHERE id = ?", (run_id, plan_id))
        conn.commit()
    parts = _parts(conn, plan_id)
    for need in part.part_needs():
        dep = _task(conn, parts.get(need.part))
        if dep is not None:
            store.add_dependency(conn, task_id, int(dep["id"]))
    built = f", built on task {below['id']}" if below is not None else ""
    text = f"plan {plan.key}: started part {part.id} ({part.title}) as task {task_id}{built}"
    status = task["status"] if task is not None else None
    if status in UNHEALTHY:
        # A start whose answer never came may have ended badly; say so, and how on.
        text += f", which is {status}: {_how_on(conn, task_id)}"
    _news(
        conn,
        said,
        text,
        kind="plan_part_started",
        payload={
            "plan": plan.key,
            "part": part.id,
            "task_id": task_id,
            "stack_on": int(below["id"]) if below is not None else None,
        },
        run_id=task["run_id"] if task is not None else None,
        task_id=task_id,
    )
    return run_id


def mark_step(conn: sqlite3.Connection, key: str, step_id: str, state: str) -> None:
    row, plan = load(conn, key)
    if step_id not in {s.id for s in plan.steps}:
        raise PlanError(f"plan {key} has no step {step_id!r}")
    if row["status"] != "approved":
        raise PlanError(f"plan {key} is {row['status']}, not approved")
    fields: dict[str, Any] = {"state": state}
    if state == "done":
        fields["done_at"] = _now()
    _set_step(conn, int(row["id"]), step_id, **fields)
    store.append_event(conn, kind=f"plan_step_{state}", payload={"plan": key, "step": step_id})


def _on_answer(conn: sqlite3.Connection, card: deck.Card, outcome: deck.Outcome) -> list[str]:
    """Approving a plan records its chain and starts what can start; a step answer marks it."""
    try:
        if card.key.startswith(PREFIX):
            key = card.key[len(PREFIX) :]
            if outcome.action == "answer" and outcome.answer == "approve":
                approve(conn, key, decision_id=outcome.decision_id)
                started = advance(conn, key)
                return ["Now: " + "; ".join(started) + "."] if started else []
            if outcome.action == "answer" and outcome.answer == "later":
                _set_status(conn, key, "saved")
            elif outcome.action == "decline" or outcome.answer == "abandon":
                _set_status(conn, key, "abandoned")
            return []
        if card.key.startswith(STEP_PREFIX):
            key, _, step_id = card.key[len(STEP_PREFIX) :].rpartition(":")
            if outcome.action == "answer" and outcome.answer == "done":
                mark_step(conn, key, step_id, "done")
                started = advance(conn, key)
                tail = (" Now: " + "; ".join(started) + ".") if started else ""
                return [f"Step {step_id} of plan {key} is done.{tail}"]
            if outcome.action == "decline" or outcome.answer == "cannot":
                mark_step(conn, key, step_id, "refused")
                return [
                    f"The parts of plan {key} that need step {step_id} keep waiting; find out "
                    f"what is in the way, then `mm plan step-done {key} {step_id}` once it is done."
                ]
            if outcome.action == "written":
                return [
                    f"If their words mean step {step_id} is done, record it with "
                    f"`mm plan step-done {key} {step_id}`."
                ]
    except Exception as exc:  # noqa: BLE001 - the answer is recorded either way
        return [f"(recording it on plan state failed: {exc}; run `mm plan show`.)"]
    return []


# --------------------------------------------------------------------------- #
# mm plan show
# --------------------------------------------------------------------------- #


_STATUS_WORDS = {
    "proposed": "on the deck, waiting for your approval",
    "approved": "approved; parts start by themselves",
    "saved": "saved for later; nothing starts",
    "abandoned": "abandoned; nothing starts",
    "superseded": "superseded by a newer plan; nothing more starts",
}


def describe(conn: sqlite3.Connection, key: str) -> str:
    row, plan = load(conn, key)
    status = row["status"]
    lines = [f"plan {plan.key}: {plan.title} ({_STATUS_WORDS.get(status, status)})"]
    parts, steps = _parts(conn, int(row["id"])), _steps(conn, int(row["id"]))
    ordered, _levels = order(plan)
    for part in ordered:
        head = f"  part {part.id} “{part.title}” ({part.repo}, {part.review} review)"
        prow = parts.get(part.id)
        if status != "approved" or prow is None:
            lines.append(f"{head}: {starts_when(plan, part)}")
            continue
        task = _task(conn, prow)
        state = prow["state"]
        if state == "done":
            lines.append(f"{head}: done; task {prow['task_id']} merged.")
        elif state == "dispatched":
            where = f"task {prow['task_id']}"
            if task is not None:
                where += f", {task['status']}"
                if task["branch"]:
                    where += f", branch {task['branch']}"
            lines.append(f"{head}: started ({where}).")
        elif state == "starting" and prow["last_error"]:
            lines.append(
                f"{head}: starting; the supervisor has not confirmed it yet, so it is linked "
                "to its task once one appears and is not started again meanwhile."
            )
        elif state == "starting":
            lines.append(f"{head}: starting now.")
        else:
            reasons = waiting_on(conn, plan, part, parts, steps)
            if reasons:
                lines.append(f"{head}: waiting; it " + "; it ".join(reasons) + ".")
            elif not part.brief:
                lines.append(f"{head}: {needs_brief_text(plan, part)}.")
            elif prow["last_error"]:
                first = prow["last_error"].splitlines()[0]
                lines.append(
                    f"{head}: ready, but the last start was refused: {first} "
                    "(the next heartbeat tries again)."
                )
            else:
                lines.append(f"{head}: ready; it starts on the next heartbeat.")
    for step in plan.steps:
        head = f"  step {step.id} “{step.title}” (only you)"
        srow = steps.get(step.id)
        state = srow["state"] if srow is not None and status == "approved" else None
        if state == "done":
            lines.append(f"{head}: done.")
        elif state == "asked":
            lines.append(f"{head}: asked; it is on the deck as {srow['card_key']}.")
        elif state == "refused":
            lines.append(f"{head}: you said you can't do this yet; the parts that need it wait.")
        else:
            lines.append(f"{head}: {asked_when(plan, step)}")
    return "\n".join(lines)


def to_json(conn: sqlite3.Connection, key: str) -> dict[str, Any]:
    row, plan = load(conn, key)
    parts, steps = _parts(conn, int(row["id"])), _steps(conn, int(row["id"]))
    out: dict[str, Any] = {"key": plan.key, "title": plan.title, "status": row["status"]}
    out["parts"] = [
        {
            **p.to_dict(),
            "starts_when": starts_when(plan, p),
            "state": parts[p.id]["state"] if p.id in parts else None,
            "task_id": parts[p.id]["task_id"] if p.id in parts else None,
            "waiting_on": waiting_on(conn, plan, p, parts, steps) if p.id in parts else [],
        }
        for p in plan.parts
    ]
    out["user_steps"] = [
        {**s.to_dict(), "state": steps[s.id]["state"] if s.id in steps else None}
        for s in plan.steps
    ]
    return out


PLAN_CSS = """
.plan-card > * + * { margin-top: var(--ads-space-200); }
.plan-steps ul { margin: var(--ads-space-050) 0 0; padding-left: var(--ads-space-250); }
.plan-steps li + li { margin-top: var(--ads-space-050); }
.plan-steps__when { display: block; color: var(--ads-color-text-subtle); font-size: 12px; }
.plan-flow { margin: 0; }
.plan-flow__svg { display: block; width: 100%; height: auto; }
.plan-flow__svg--tall { display: none; max-width: 420px; margin: 0 auto; }
.plan-flow__node rect { fill: var(--ads-surface-raised); stroke: var(--ads-border-bold);
  stroke-width: 1.25; }
.plan-flow__node--careful rect { stroke: var(--ads-border-warning); stroke-width: 2; }
.plan-flow__node--step rect { fill: var(--ads-bg-warning); stroke: var(--ads-border-warning);
  stroke-dasharray: 5 3; }
.plan-flow__node:focus { outline: none; }
.plan-flow__node:focus rect, .plan-flow__node:hover rect { stroke: var(--ads-border-focused);
  stroke-width: 2.5; }
.plan-flow__eyebrow { font-size: 11px; font-weight: 600; letter-spacing: 0.02em;
  fill: var(--ads-color-text-subtle); }
.plan-flow__title { font-size: 13px; fill: var(--ads-color-text); }
.plan-flow__edge path { fill: none; stroke: var(--ads-border-brand); stroke-width: 1.5; }
.plan-flow__edge--merged path { stroke: var(--ads-color-text-subtle); }
.plan-flow__edge--step path { stroke: var(--ads-border-warning); stroke-dasharray: 5 4; }
.plan-flow__edge text { font-size: 11px; fill: var(--ads-color-text-subtle);
  paint-order: stroke; stroke: var(--ads-surface-raised); stroke-width: 4px;
  stroke-linejoin: round; }
.plan-flow__arrow { fill: var(--ads-border-brand); }
.plan-flow__eyebrow--step { fill: var(--ads-color-text-warning); }
.plan-flow figcaption { margin-top: var(--ads-space-050); }
.plan-strip { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--ads-border); }
.plan-strip__row { padding: var(--ads-space-100) 0; border-bottom: 1px solid var(--ads-border); }
.plan-strip__row > * + * { margin-top: var(--ads-space-025); }
.plan-strip__head { display: flex; flex-wrap: wrap; align-items: baseline;
  gap: var(--ads-space-050) var(--ads-space-100); }
.plan-strip__id { font-size: 13px; font-weight: 600; color: var(--ads-color-text-subtle); }
.plan-strip__row--step .plan-strip__id { color: var(--ads-color-text-warning); }
.plan-strip__repo { font-size: 12px; color: var(--ads-color-text-subtlest); }
.plan-strip__when { font-weight: 500; }
.plan-strip__goal { font-size: 13px; color: var(--ads-color-text-subtle); }
.plan-review { font-size: 11px; padding: 0 6px;
  border-radius: var(--ads-radius-small); background: var(--ads-accent-gray-bg);
  color: var(--ads-accent-gray-text); }
.plan-review--careful { background: var(--ads-accent-yellow-bg);
  color: var(--ads-accent-yellow-text); }
@media (max-width: 640px) {
  .plan-flow__svg--wide { display: none; }
  .plan-flow__svg--tall { display: block; }
}
"""


deck.register_kind(
    deck.CardKind(
        "plan",
        "Plan",
        _body,
        _next,
        facts=_facts,
        css=PLAN_CSS,
    )
)
deck.register_source(deck.CardSource("plan", PREFIX, _plan_cards))
deck.register_answer_hook(_on_answer)
