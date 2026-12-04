"""``mm memory sweep``: the commands that keep memory clean (issue #153).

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
