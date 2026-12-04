"""``mm memory sweep`` and ``mm memory triage``: the commands that keep memory clean (issue #153).

They hang off ``mm memory`` (see :func:`add_parsers`); the engines live in
:mod:`middle_manager.memory_sweep`.
"""

from __future__ import annotations

import argparse
import json


def add_parsers(msub) -> None:
    sweep = msub.add_parser(
        "sweep",
        help="find stale notes and conflicting learnings and put them on the deck",
    )
    sweep.add_argument("--json", action="store_true", help="machine-readable output")
    sweep.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="print what it finds without putting cards on the deck",
    )
    sweep.set_defaults(func=_cmd_sweep)
    triage = msub.add_parser(
        "triage",
        help="suggest a class for every existing memory entry: learning, note or retire",
    )
    triage.add_argument("--json", action="store_true", help="machine-readable output")
    triage.add_argument(
        "--apply-suggested",
        dest="apply_suggested",
        action="store_true",
        help="apply the suggestions now: record learnings and notes, archive the rest",
    )
    triage.set_defaults(func=_cmd_triage)


def _cmd_sweep(args: argparse.Namespace) -> int:
    from middle_manager import memory_sweep
    from middle_manager.state import init_db

    conn = init_db()
    try:
        result = memory_sweep.sweep(conn, dry_run=args.dry_run, trigger="manual")
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(memory_sweep.render(result))
    return 0


def _cmd_triage(args: argparse.Namespace) -> int:
    from middle_manager import deck, memory_triage
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.apply_suggested:
            result = memory_triage.apply(conn)
            row = conn.execute(
                "SELECT status FROM cards WHERE key = ?", (memory_triage.CARD_KEY,)
            ).fetchone()
            if row is not None and row["status"] in deck.SHOWN:
                deck.withdraw(conn, memory_triage.CARD_KEY)
            if args.json:
                print(json.dumps(result.to_dict(), indent=2))
            else:
                print(f"applied: {result.summary()}")
                for name in result.archives:
                    print(f"archive: {name}")
            return 0
        found = memory_triage.triage(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(found.to_dict(), indent=2))
        return 0
    print(memory_triage.render(found.suggestions))
    if found.doc:
        print(f"document: {found.doc} (`mm doc list`); the Command Center shows it")
    if found.card:
        print(f"on the deck: {found.card}")
    if found.note:
        print(found.note)
    return 0
