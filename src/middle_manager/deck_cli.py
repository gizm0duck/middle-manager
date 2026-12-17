"""``mm card`` and ``mm deck``: the command surface for :mod:`middle_manager.deck`.

Kept out of ``cli.py`` (already far past the source-line ceiling) so the parser
and the printing sit next to each other.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path


def add_parsers(sub) -> None:
    card = sub.add_parser("card", help="put a call for the user on the deck, or take one off")
    csub = card.add_subparsers(dest="card_cmd", required=True)
    cadd = csub.add_parser(
        "add",
        help="add (or revise, same key) a card on the deck",
        description=(
            "Add one decision for the user to the deck. Adding an open key again revises it; "
            "a key the user already answered is refused."
        ),
    )
    cadd.add_argument("--key", required=True, help="stable key, e.g. saved-searches-limit")
    cadd.add_argument("--title", required=True, help="the question, as a question")
    body = cadd.add_mutually_exclusive_group()
    body.add_argument("--body-file", type=Path, help="HTML body (context, evidence)")
    body.add_argument("--body", help="HTML body, inline")
    cadd.add_argument(
        "--option",
        action="append",
        default=[],
        metavar="'value|label|description'",
        help="an answer the user can pick; repeat 2-4 times",
    )
    cadd.add_argument("--recommend", required=True, metavar="VALUE", help="your pick")
    cadd.add_argument("--as-built", metavar="VALUE", help="the option that matches today's build")
    cadd.add_argument("--repo", help="registered repository this is about")
    cadd.add_argument("--task", type=int, dest="task_id", help="task this is about")
    cadd.add_argument("--asked", help="the user's own words that prompted it")
    cadd.add_argument("--why-now", default="", metavar="TEXT", help="a short phrase for the list")
    cadd.add_argument("--holds-up", default="", metavar="TEXT", help="what waits on the answer")
    cadd.add_argument("--after", default="", metavar="TEXT", help="what happens once answered")
    cadd.add_argument("--first", action="store_true", help="the user should decide this first")
    cadd.add_argument(
        "--evidence",
        action="append",
        default=[],
        metavar="KIND|TEXT|URL",
        help="what it rests on: verified, judgment or unchecked, then the fact (URL optional)",
    )
    cadd.add_argument(
        "--undo",
        action="append",
        default=[],
        metavar="VALUE=HOW",
        help="how hard a choice is to take back: easy, hard or no",
    )
    cadd.add_argument("--kind", default="decision", help="card kind (default: decision)")
    cwd = csub.add_parser("withdraw", help="take a card off the deck unanswered")
    cwd.add_argument("key")
    card.set_defaults(func=_cmd_card)

    deck_p = sub.add_parser("deck", help="render the deck of calls waiting on the user")
    dsub = deck_p.add_subparsers(dest="deck_cmd")
    dlist = dsub.add_parser("list", help="one line per card on the deck")
    dlist.add_argument("--json", action="store_true")
    dans = dsub.add_parser("answer", help="record the user's answer to a card")
    dans.add_argument("key")
    how = dans.add_mutually_exclusive_group(required=True)
    how.add_argument("--answer", metavar="VALUE", help="the option the user picked")
    how.add_argument("--written", metavar="TEXT", help="the user's own answer")
    how.add_argument("--decline", action="store_true", help="the user declined")
    how.add_argument("--put-aside", dest="put_aside", action="store_true", help="answer later")
    dans.add_argument("--note", help="anything the user added")
    deck_p.set_defaults(func=_cmd_deck)


def _summary(conn) -> tuple[Path, str]:
    from middle_manager import deck, deck_page

    path = deck_page.write(conn)
    cards = deck.open_cards(conn)
    waiting = sum(1 for c in cards if c.status == "open")
    aside = len(cards) - waiting
    line = f"{waiting} card{'s' if waiting != 1 else ''} waiting on you"
    if aside:
        line += f", {aside} put aside"
    return path, line


def _cmd_card(args: argparse.Namespace) -> int:
    from middle_manager import decisions, deck
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.card_cmd == "add":
            body = args.body_file.read_text(encoding="utf-8") if args.body_file else args.body or ""
            options = [deck.parse_option(spec) for spec in args.option]
            for spec in args.undo:
                value, _, how = spec.partition("=")
                option = next((o for o in options if o.value == value), None)
                if option is None or how not in deck.UNDO:
                    raise deck.CardError(f"--undo is an option's value=easy|hard|no, got {spec!r}")
                option.undo = how
            at = datetime.now(UTC).isoformat(timespec="seconds")
            details = deck.Details(
                why_now=args.why_now.strip(),
                holds_up=args.holds_up.strip(),
                after=args.after.strip(),
                first=args.first,
                evidence=tuple(deck.parse_evidence(spec, at=at) for spec in args.evidence),
            )
            prior = decisions.find_matching(conn, args.title)
            card, revised = deck.add_card(
                conn,
                key=args.key,
                title=args.title,
                body=body,
                options=options,
                recommend=args.recommend,
                as_built=args.as_built,
                repo=args.repo,
                task_id=args.task_id,
                asked=args.asked,
                kind=args.kind,
                details=details,
            )
            if prior is not None:
                print(
                    f"note: decision #{prior.id} already answered this question: {prior.answer}",
                    file=sys.stderr,
                )
            path, line = _summary(conn)
            verb = f"revised (revision {card.revision})" if revised else "added"
            print(f"card {card.key} {verb}")
            print(f"deck: {path} ({line})")
            from middle_manager.command_center import server
            from middle_manager.config import app_policy

            print(server.show_the_user(server.url(app_policy().port), f"/#card={card.key}"))
            return 0
        if args.card_cmd == "withdraw":
            deck.withdraw(conn, args.key)
            path, line = _summary(conn)
            print(f"card {args.key} withdrawn")
            print(f"deck: {path} ({line})")
            return 0
    except (deck.CardError, decisions.StaleDecision, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 2


def _cmd_deck(args: argparse.Namespace) -> int:
    import json

    from middle_manager import deck, worker_process
    from middle_manager.state import init_db

    conn = init_db()
    if args.deck_cmd is None:
        path, line = _summary(conn)
        print(path)
        print(line)
        return 0
    if args.deck_cmd == "list":
        cards = deck.open_cards(conn)
        if args.json:
            print(json.dumps([c.to_dict() for c in cards], indent=2))
            return 0
        if not cards:
            print("nothing waits on you")
            return 0
        for c in cards:
            flags = []
            if c.status == "put_aside":
                flags.append("put aside")
            if c.blocks_worker:
                flags.append("blocks a running worker")
            if c.task_id is not None:
                flags.append(f"task {c.task_id}")
            rec = next((o.value for o in c.options if o.recommended), None)
            if rec:
                flags.append(f"recommended: {rec}")
            tail = f" ({', '.join(flags)})" if flags else ""
            print(f"{c.key} [{deck.kind_of(c).label}] {c.title}{tail}")
        return 0
    if args.deck_cmd == "answer":
        refused = worker_process.refusal("answering a card")
        if refused:
            print(refused, file=sys.stderr)
            return 1
        if args.answer is not None:
            action, kw = "answer", {"value": args.answer}
        elif args.written is not None:
            action, kw = "written", {"written": args.written}
        elif args.decline:
            action, kw = "decline", {}
        else:
            action, kw = "put_aside", {}
        try:
            card, outcome, next_step = deck.answer(
                conn, args.key, action=action, note=args.note, **kw
            )
        except deck.CardError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        path, line = _summary(conn)
        recorded = f" (decision #{outcome.decision_id})" if outcome.decision_id else ""
        print(f"card {card.key}: {action.replace('_', ' ')} recorded{recorded}")
        print(f"next: {next_step}")
        print(f"deck: {path} ({line})")
        return 0
    return 2
