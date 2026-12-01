"""``mm report``: file a worker's final report, or show the one on record.

See :mod:`middle_manager.final_report` for the shape. Kept out of ``cli.py`` so the
parser and the printing sit next to each other.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def add_parser(sub) -> None:
    rep = sub.add_parser(
        "report",
        help="file your final report (five headings, seven risk ratings), or show it",
        description=(
            "File a final report bound to the worktree's head commit: a Markdown file with "
            "the headings Intent, What changed, Verified, Risk and Not done, and under Risk "
            "one '- <axis>: low|medium|high — <why>' line for each of the seven axes. "
            "Delivery refuses without one bound to the approved head. Without --file, show "
            "the newest report."
        ),
    )
    rep.add_argument("task_id", type=int)
    rep.add_argument("--file", type=Path, help="the report, as Markdown")
    rep.add_argument("--json", action="store_true", help="show the newest report as JSON")
    rep.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    from middle_manager import final_report
    from middle_manager.state import init_db

    conn = init_db()
    if args.file is not None:
        try:
            text = args.file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"cannot read {args.file}: {exc}", file=sys.stderr)
            return 1
        try:
            filed = final_report.file_report(args.task_id, text, conn=conn)
        except final_report.ReportError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        pictures = f", {filed['figures']} picture(s)" if filed["figures"] else ""
        print(
            f"task {args.task_id}: final report #{filed['report_id']} filed at "
            f"{filed['head_sha'][:8]}{pictures}"
        )
        print("A new commit after this needs the report filed again at the new head.")
        return 0
    row = final_report.latest(conn, args.task_id)
    if row is None:
        print(
            f"task {args.task_id}: no final report; file one with "
            f"`mm report {args.task_id} --file <markdown>`"
        )
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "report_id": row["id"],
                    "head_sha": row["head_sha"],
                    "sections": final_report.sections(row),
                    "ratings": final_report.effective_ratings(conn, row),
                    "figures": final_report.figures(row),
                    "added": row["added"],
                    "removed": row["removed"],
                    "filed_at": row["created_at"],
                },
                indent=2,
            )
        )
        return 0
    print(final_report.show_block(conn, args.task_id, row["head_sha"]))
    print()
    print(row["body"].rstrip())
    return 0
