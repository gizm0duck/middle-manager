"""``mm app demo``: seed a throwaway home so the Command Center has something to show.

Everything here is invented: a repository called ``web-app``, people called Ana
and Ben, a channel called ``#web-app``, four services in a sample map, and two
routines that read bundled sample files. It
never touches the caller's own home; the caller points ``MM_HOME`` at a fresh
directory first.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from middle_manager import deck, final_report, plan_parts, progress
from middle_manager.command_center import docs, inbox, maps, routine_demo, wake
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

#: The manager-brief skill's template: a made-up brief, shown as a document.
BRIEF_TEMPLATE = (
    Path(__file__).resolve().parents[3] / ".agents/skills/manager-brief/assets/template.html"
)
#: A stand-in when the skills are not next to the code.
BRIEF_FALLBACK = """<h1>Search latency is back on track</h1>
<p>Two workstreams on schedule, one needs a second engineer.</p>
<ul><li>Search latency: 180 ms at p95, down from 420.</li>
<li>Billing migration: 2 of 5 invoice types moved.</li></ul>
"""


def _brief_text() -> tuple[str, str]:
    try:
        return BRIEF_TEMPLATE.read_text(encoding="utf-8"), "html"
    except OSError:
        return BRIEF_FALLBACK, "html"


_EX = "https://example.test/acme"


def launch_map() -> dict:
    """A made-up launch of one feature across four services: lanes, mixed statuses,
    one decision and two walks."""

    def node(nid, lane, title, sub, status, owners, desc, links=(), **extra):
        return {
            "id": nid,
            "lane": lane,
            "title": title,
            "sub": sub,
            "status": status,
            "owners": list(owners),
            "desc": desc,
            "links": [{"label": label, "url": url} for label, url in links],
            **extra,
        }

    return {
        "key": "sharing-launch",
        "title": "Sharing can launch once the access check lands; the rest is ready or close",
        "summary": [
            "Shared searches touch four services. Three are done or in review; the access "
            "check in the auth service is the one piece that blocks turning it on.",
            "The access check waits on the call about who can open a shared link (on your "
            "deck). Once that is answered it is about two days of work, then an internal trial.",
            "One call is on this map for you: whether to turn sharing on for everyone at once "
            "or ramp it up by workspace.",
        ],
        "statuses": [
            {"id": "done", "label": "Done", "icon": "✓", "tone": "good"},
            {"id": "review", "label": "In review", "icon": "◐", "tone": "active"},
            {"id": "todo", "label": "To do", "icon": "·", "tone": "todo"},
            {"id": "call", "label": "Needs a call", "icon": "?", "tone": "warn"},
            {"id": "blocked", "label": "Blocked", "icon": "✕", "tone": "risk"},
        ],
        "lanes": [
            {"id": "web", "title": "Web app", "sub": "what people click"},
            {"id": "search", "title": "Search API", "sub": "stores and serves links"},
            {"id": "notify", "title": "Notifications", "sub": "emails about shares"},
            {"id": "auth", "title": "Auth service", "sub": "who may see what"},
            {"id": "launch", "title": "Launch", "sub": "steps to turn it on"},
        ],
        "nodes": [
            node(
                "dialog",
                "web",
                "Share dialog",
                "pull request #52",
                "review",
                ["Ana Lima"],
                "The button and dialog that create a share link. In review; one comment left "
                "about the copy on the confirm button.",
                [("Pull request #52", f"{_EX}/web-app/pull/52")],
                evidence="The review thread on #52 lists one open comment.",
            ),
            node(
                "flag",
                "web",
                "Feature flag",
                "sharing-enabled",
                "done",
                ["Ana Lima"],
                "Hides everything about sharing until it is turned on. Merged and off.",
                [("Pull request #47", f"{_EX}/web-app/pull/47")],
            ),
            node(
                "shared-page",
                "web",
                "Shared search page",
                "not started",
                "todo",
                ["Ben Ortiz"],
                "The page a recipient lands on. It shows the results the recipient is allowed "
                "to see, never the sharer's.",
            ),
            node(
                "endpoint",
                "search",
                "Share endpoint",
                "POST /shares",
                "done",
                ["Ben Ortiz"],
                "Creates a share link for a saved search and returns its address.",
                [("Pull request #61", f"{_EX}/search-api/pull/61")],
            ),
            node(
                "links-table",
                "search",
                "Share links table",
                "migration 0042",
                "done",
                ["Ben Ortiz"],
                "Stores each link, who made it and when it expires.",
                [("Pull request #60", f"{_EX}/search-api/pull/60")],
            ),
            node(
                "filter",
                "search",
                "Filter results by access",
                "pull request #64",
                "review",
                ["Ben Ortiz"],
                "Runs the shared search as the recipient and drops results they cannot see. "
                "Calls the access check for each project.",
                [("Pull request #64", f"{_EX}/search-api/pull/64")],
            ),
            node(
                "share-email",
                "notify",
                "Share email",
                "template and sender",
                "review",
                ["Chris Park"],
                "Tells the recipient someone shared a search with them, with the link.",
                [("Pull request #18", f"{_EX}/notify-service/pull/18")],
            ),
            node(
                "digest",
                "notify",
                "Weekly digest",
                "later",
                "todo",
                ["Chris Park"],
                "A weekly email of new results for a saved search. Reuses the share email's "
                "template; not needed for launch.",
            ),
            node(
                "access",
                "auth",
                "Access check",
                "can this person see it?",
                "blocked",
                ["Dana Ruiz"],
                "One call that answers whether a person may see a project's results. Blocked "
                "on the call about who can open a shared link.",
                [("The call on your deck", "/#card=share-scope")],
                evidence="The auth service has no per-project check today; see its design note.",
            ),
            node(
                "trial",
                "launch",
                "Internal trial",
                "one week, our workspace",
                "todo",
                ["Ana Lima"],
                "Turn the flag on for our own workspace for a week and watch the "
                "error rate and the support queue.",
            ),
            node(
                "help",
                "launch",
                "Help article",
                "draft",
                "todo",
                ["Chris Park"],
                "How to share a search and who can open the link.",
            ),
            node(
                "rollout",
                "launch",
                "Rollout plan",
                "your call",
                "call",
                [],
                "How sharing reaches everyone once the trial is clean.",
                decision={
                    "question": "Turn sharing on for everyone at once, or ramp up by workspace?",
                    "options": [
                        {
                            "value": "all",
                            "label": "Everyone at once",
                            "description": "Simplest; one announcement.",
                        },
                        {
                            "value": "ramp",
                            "label": "Ramp by workspace",
                            "description": "Ten percent, then half, then all, a few days apart.",
                        },
                    ],
                    "recommend": "ramp",
                },
            ),
            node(
                "go",
                "launch",
                "Turn it on",
                "flag on for everyone",
                "todo",
                ["Ana Lima"],
                "Flip the flag for every workspace, the way the rollout call says.",
            ),
        ],
        "edges": [
            {"from": "dialog", "to": "endpoint", "reason": "creates a link", "kind": "flow"},
            {"from": "endpoint", "to": "links-table", "reason": "stores it", "kind": "flow"},
            {"from": "endpoint", "to": "share-email", "reason": "notifies", "kind": "flow"},
            {"from": "share-email", "to": "shared-page", "reason": "links to", "kind": "flow"},
            {"from": "shared-page", "to": "filter", "reason": "asks for results", "kind": "flow"},
            {"from": "filter", "to": "access", "reason": "checks access", "kind": "flow"},
            {"from": "links-table", "to": "filter", "reason": "reads the link", "kind": "feeds"},
            {"from": "digest", "to": "share-email", "reason": "reuses template", "kind": "feeds"},
            {"from": "flag", "to": "trial", "reason": "turns it on", "kind": "feeds"},
            {"from": "access", "to": "trial", "reason": "must land first", "kind": "blocks"},
            {"from": "trial", "to": "go", "reason": "proves it", "kind": "feeds"},
            {"from": "help", "to": "go", "reason": "ready before", "kind": "feeds"},
            {"from": "rollout", "to": "go", "reason": "decides how", "kind": "decides"},
        ],
        "walks": [
            {
                "id": "one-share",
                "label": "Follow one share",
                "mode": "path",
                "path": ["dialog", "endpoint", "share-email", "shared-page", "filter", "access"],
            },
            {
                "id": "blockers",
                "label": "What blocks launch",
                "mode": "spotlight",
                "path": ["access", "trial", "help", "rollout", "go"],
            },
        ],
        "not_verified": [
            "The two-day estimate for the access check is the auth team's guess, not measured.",
            "Whether the weekly digest can reuse the share email's template unchanged.",
        ],
        "sources": [
            {"label": "Search: what's next", "url": "/proposals/search-next"},
            {"label": "Share API pull request", "url": f"{_EX}/search-api/pull/61"},
            {"label": "Auth service design note"},
        ],
    }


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
    # A brief to read, with two comments on parts of it: one answered, one waiting.
    text, fmt = _brief_text()
    brief, _ = docs.add(
        conn, key="weekly-brief", title="Weekly brief", text=text, fmt=fmt, kind=docs.DOCUMENT
    )
    anchors = docs.page_of(brief)[1]
    for said, quote, reply in (
        ("Is four weeks with two people, or one?", "4 weeks", "Two people: four weeks."),
        ("Can we ask the queue owners this week instead?", "Nobody owns it yet", None),
    ):
        holding = [a for a, t in anchors.items() if quote in t] or list(anchors)
        anchor = min(holding, key=lambda a: len(anchors[a]))
        comment = docs.add_comment(
            conn, "weekly-brief", docs.PAGE, said, anchor=anchor, quote=quote
        )
        if reply:
            docs.resolve(conn, "weekly-brief", comment, reply)
    # A map, opened once and then revised, so its changed pieces show.
    spec = launch_map()
    first_spec = json.loads(json.dumps(spec))
    for n in first_spec["nodes"]:
        if n["id"] == "access":
            n["status"], n["sub"] = "todo", "not started"
    maps.add(conn, first_spec)
    maps.mark_viewed(conn, spec["key"])
    maps.add(conn, spec)
    maps.add_comment(
        conn, spec["key"], "trial", "Can the trial include the support team's workspace too?"
    )
    # Two routines with past runs; the newest triage run waits on the manager.
    routine_runs = routine_demo.seed(conn)
    wake.touch_manager(conn)
    return {
        "routines": ["dependency-freshness", "morning-pr-triage"],
        "waiting_run": routine_runs["waiting"],
        "home": str(home),
        "task": task_id,
        "plan": "sharing",
        "map": "sharing-launch",
        "document": "weekly-brief",
        "mentions": [first, second],
    }
