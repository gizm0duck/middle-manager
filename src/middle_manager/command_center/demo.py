"""``mm app demo``: seed a throwaway home so the Command Center has something to show.

Everything here is invented: a repository called ``web-app``, people called Ana
and Ben, a channel called ``#web-app``. It never touches the caller's own home;
the caller points ``MM_HOME`` at a fresh directory first.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from middle_manager import deck, final_report, plan_parts, progress
from middle_manager.command_center import docs, inbox, wake
from middle_manager.state import init_db, store

BRIEF = """# {title}

## Goals
Ship the {title} layer with tests.

## Intent
Users want to keep a search and run it again later.

## In scope
The {title} layer only.
Pre-authorised adjacent changes: none.

## Out of scope
Every other layer.
"""

REPORT = """# Saved searches

## Intent
Let people keep a search and run it again later.

## What changed
- A **Save** button on the results page.
- A saved-searches list in the sidebar, capped at fifty per person.

## Verified
`make test`: 312 passed.

## Risk
- Blast radius: medium — touches the shared search store
- Behavior: low — nothing visible until the flag is on
- Undo: low — a revert
- Evidence: medium — tests only, no end-to-end run
- Sensitivity: low — no personal data
- Novelty: low — same pattern as the saved filters
- Dependencies: low — none

## Not done
Sharing a saved search with a teammate.
"""

PROPOSAL = """# Search improvements for next quarter

## Where we are
Searches are fast, but people lose them: **six in ten** repeat a search they ran the
day before. Saved searches (now waiting on your merge) fix the first half.

## What I propose next
- Share a saved search with a teammate by link.
- A weekly email of new results for a saved search.

The one call this needs from you is on the deck:
[should shared searches be visible to the whole workspace?](/#card=share-scope)
"""


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(root: Path) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Demo")
    _git(root, "config", "user.email", "demo@example.com")
    (root / "README.md").write_text("web app\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root, _git(root, "rev-parse", "HEAD")


def seed(home: Path) -> dict[str, object]:
    """Fill the home at ``MM_HOME`` (already set by the caller) with a small, believable day."""
    conn = init_db()
    work = home / "demo-work"
    repo_path, base = _repo(work / "web-app")
    repo_id = store.add_repo(
        conn,
        name="web-app",
        origin=str(repo_path),
        local_path=str(repo_path),
        default_branch="main",
        base_sha=base,
    )

    # A delivered change with a final report: the merge card.
    run_id = store.create_run(conn, "Let people save a search and run it again")
    task_id = store.add_task(conn, run_id=run_id, title="Saved searches", repo_id=repo_id)
    (repo_path / "search.py").write_text("def save(query):\n    return query\n")
    _git(repo_path, "add", "search.py")
    _git(repo_path, "commit", "-qm", "Saved searches")
    head = _git(repo_path, "rev-parse", "HEAD")
    store.update_task_fields(
        conn, task_id, worktree_path=str(repo_path), branch="mm/saved-searches", base_sha=base
    )
    store.append_event(
        conn,
        kind="dispatched",
        payload={"task_id": task_id, "title": "Saved searches", "provider": "codex"},
        run_id=run_id,
        task_id=task_id,
    )
    store.set_task_status(conn, task_id, "in_progress")
    progress.record(
        task_id, phase="plan", note="Add a save endpoint and a sidebar list.", conn=conn
    )
    progress.record(task_id, phase="test", note="312 passed; adding the cap test.", conn=conn)
    progress.record(task_id, phase="done", note="Pushed; final report filed.", conn=conn)
    final_report.file_report(task_id, REPORT, conn=conn)
    conn.execute(
        "INSERT INTO reviews (task_id, base_sha, head_sha, verdict, findings, note, created_at) "
        "VALUES (?, ?, ?, 'approved', '', 'Read the diff and the cap test.', ?)",
        (task_id, base, head, wake.now_iso()),
    )
    conn.commit()
    store.append_event(
        conn,
        kind="reviewed",
        payload={
            "task_id": task_id,
            "verdict": "approved",
            "head_sha": head,
            "note": "Looks right.",
        },
        run_id=run_id,
        task_id=task_id,
    )
    store.set_task_status(conn, task_id, "delivered")
    store.append_event(
        conn,
        kind="delivered",
        payload={
            "task_id": task_id,
            "branch": "mm/saved-searches",
            "head_sha": head,
            "pr_url": "https://example.test/acme/web-app/pull/41",
            "pr_exists": True,
        },
        run_id=run_id,
        task_id=task_id,
    )

    # A decision card.
    deck.add_card(
        conn,
        key="share-scope",
        title="Should shared searches be visible to the whole workspace?",
        body="<p>Sharing by link is next. Workspace-wide is simpler; per-person is safer for "
        "searches over private projects.</p>",
        options=[
            deck.Option("workspace", "Whole workspace", "Anyone with the link in the workspace"),
            deck.Option("people", "Only people I pick", "The sharer names who can open it"),
        ],
        recommend="people",
        repo="web-app",
        asked="can we let people share searches?",
    )

    # A three-part plan.
    plan_dir = work / "plan"
    (plan_dir / "briefs").mkdir(parents=True, exist_ok=True)
    parts = []
    for pid, title in (("api", "Share API"), ("ui", "Share dialog"), ("email", "Weekly email")):
        (plan_dir / "briefs" / f"{pid}.md").write_text(BRIEF.format(title=title))
        parts.append(
            {
                "id": pid,
                "title": title,
                "goal": f"The {title.lower()} layer.",
                "repo": "web-app",
                "brief": f"briefs/{pid}.md",
            }
        )
    parts[1]["stack_on"] = "api"
    parts[2]["needs"] = [{"part": "api", "when": "merged"}]
    plan_file = plan_dir / "plan.json"
    plan_file.write_text(json.dumps({"summary": "Three pull requests.", "parts": parts}))
    plan_parts.add_plan(conn, key="sharing", title="Share saved searches", file=plan_file)

    # Two Slack mentions; one already has a draft.
    now = time.time()

    def ts(minutes_ago: int) -> str:
        return f"{now - minutes_ago * 60:.6f}"

    first, second = f"C0DEMO-{ts(95)}", f"D0DEMO-{ts(20)}"
    inbox.sync(
        conn,
        [
            {
                "id": first,
                "channel_id": "C0DEMO",
                "channel_name": "web-app",
                "sender": "Ana Lima",
                "sender_id": "U0ANA",
                "text": "<@U0ME> when saved searches land, can they be shared? Asking for the "
                "support team.",
                "permalink": "https://example.slack.test/archives/C0DEMO/p1764590000000100",
                "ts": ts(95),
                "thread": [
                    {
                        "sender": "Ben Ortiz",
                        "user_id": "U0BEN",
                        "text": "+1, we get this ask weekly",
                        "ts": ts(90),
                    }
                ],
            },
            {
                "id": second,
                "channel_id": "D0DEMO",
                "channel_name": None,
                "sender": "Ben Ortiz",
                "sender_id": "U0BEN",
                "text": "Do you have five minutes for the search review tomorrow?",
                "ts": ts(20),
            },
        ],
        complete=True,
        users={"U0ME": "you", "U0ANA": "Ana Lima", "U0BEN": "Ben Ortiz"},
    )
    inbox.request_draft(conn, first)
    inbox.write_draft(
        conn,
        first,
        "<@U0ANA> yes: sharing by link is next. I'll ping you and <@U0BEN> when it's in.",
    )

    # A proposal with two sections and a comment.
    docs.add(conn, key="search-next", title="Search: what's next", text=PROPOSAL, fmt="markdown")
    docs.add_comment(
        conn, "search-next", "what-i-propose-next", "Can the weekly email be opt-in per search?"
    )
    wake.touch_manager(conn)
    return {"home": str(home), "task": task_id, "plan": "sharing", "mentions": [first, second]}
