"""``mm plan``: a plan in parts (see :mod:`middle_manager.plan_parts`), and the rollout order.

``mm plan <run_id>`` still prints a run's cross-repo rollout order; it is now
``mm plan rollout <run_id>``, and the bare form is rewritten to it.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def add_parser(sub) -> None:
    plan = sub.add_parser(
        "plan",
        help="a plan in several parts the user approves once; parts start themselves",
    )
    psub = plan.add_subparsers(dest="plan_cmd", required=True)
    padd = psub.add_parser(
        "add",
        help="put a multi-part plan on the deck for the user's approval",
        description=(
            "Validate a JSON plan of parts (each with a brief that passes `mm brief lint`, or "
            "an outline when it waits on another part) and steps only the user can do, and "
            "put it on the deck as one plan card. "
            "Adding a key that is still waiting revises it."
        ),
    )
    padd.add_argument("--key", required=True, help="stable key, e.g. saved-searches")
    padd.add_argument(
        "--title", required=True, help="what the plan builds, e.g. 'Add saved searches'"
    )
    padd.add_argument("--file", required=True, type=Path, help="the plan as JSON")
    padd.add_argument(
        "--supersedes", metavar="KEY", help="an earlier plan this one replaces once approved"
    )
    pshow = psub.add_parser("show", help="each part's state and what it waits for")
    pshow.add_argument("key")
    pshow.add_argument("--json", action="store_true")
    psub.add_parser("list", help="every plan and its status")
    pstart = psub.add_parser(
        "start-ready",
        help="start every part whose needs are met now (the heartbeat does this too)",
    )
    pstart.add_argument("key", nargs="?", help="one plan (default: every approved plan)")
    pbrief = psub.add_parser(
        "brief", help="give an outlined part its brief, any time before it starts"
    )
    pbrief.add_argument("key")
    pbrief.add_argument("part")
    pbrief.add_argument("--file", required=True, type=Path, help="a brief that passes the lint")
    pdone = psub.add_parser("step-done", help="record that the user did a step only they can do")
    pdone.add_argument("key")
    pdone.add_argument("step")
    proll = psub.add_parser("rollout", help="compute cross-repo rollout order for a run")
    proll.add_argument("run_id", type=int)
    plan.set_defaults(func=run)


def _rollout(run_id: int) -> int:
    from middle_manager.crossrepo import DependencyError, rollout_plan

    try:
        plan = rollout_plan(run_id)
    except DependencyError as exc:
        print(f"plan error: {exc}", file=sys.stderr)
        return 1
    if plan.missing:
        for task, dep in plan.missing:
            print(f"task {task} depends on {dep}, which is not in this run", file=sys.stderr)
    if plan.cycles:
        for cycle in plan.cycles:
            print(f"dependency cycle among tasks: {cycle}", file=sys.stderr)
    print("rollout order: " + " -> ".join(str(t) for t in plan.order))
    return 0 if plan.ok else 1


def run(args: argparse.Namespace) -> int:
    if args.plan_cmd == "rollout":
        return _rollout(args.run_id)

    from middle_manager import deck, plan_parts
    from middle_manager.deck_cli import _summary
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.plan_cmd == "add":
            plan, revised = plan_parts.add_plan(
                conn, key=args.key, title=args.title, file=args.file, supersedes=args.supersedes
            )
            n, k = len(plan.parts), len(plan.steps)
            verb = "revised" if revised else "added"
            steps = f", {k} step{'s' if k != 1 else ''} only the user can do" if k else ""
            print(f"plan {plan.key} {verb}: {n} part{'s' if n != 1 else ''}{steps}")
            path, line = _summary(conn)
            print(f"card {plan_parts.PREFIX}{plan.key} is on the deck: {path} ({line})")
            return 0
        if args.plan_cmd == "show":
            if args.json:
                print(json.dumps(plan_parts.to_json(conn, args.key), indent=2))
            else:
                print(plan_parts.describe(conn, args.key))
            return 0
        if args.plan_cmd == "list":
            rows = conn.execute("SELECT key, title, status FROM plans ORDER BY id").fetchall()
            if not rows:
                print("no plans")
            for row in rows:
                print(f"{row['key']} [{row['status']}] {row['title']}")
            return 0
        if args.plan_cmd == "start-ready":
            said = plan_parts.advance(conn, args.key)
            print("\n".join(said) if said else "nothing new can start yet")
            if args.key:
                print(plan_parts.describe(conn, args.key))
            return 0
        if args.plan_cmd == "brief":
            plan_parts.set_brief(conn, args.key, args.part, args.file)
            print(f"part {args.part} of plan {args.key} has its brief")
            for line in plan_parts.advance(conn, args.key):
                print(line)
            return 0
        if args.plan_cmd == "step-done":
            plan_parts.mark_step(conn, args.key, args.step, "done")
            key = plan_parts.step_card_key(args.key, args.step)
            if deck.find(conn, key) is not None:
                deck.withdraw(conn, key)
            print(f"step {args.step} of plan {args.key} is done")
            for line in plan_parts.advance(conn, args.key):
                print(line)
            return 0
    except (plan_parts.PlanError, deck.CardError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 2
