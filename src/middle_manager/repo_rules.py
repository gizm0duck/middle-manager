"""Where a registered repository keeps its own rules, and which changed since last read.

A repository often publishes its own rules: ``AGENTS.md`` and ``CLAUDE.md`` (at
the root and in subfolders), ``CONTRIBUTING``, ``CODEOWNERS``, pull request
templates, CI workflows, commit hooks, harness settings and decision records.
Before this, the manager planned work and wrote briefs before reading any of them
(issue #148). Looking them up from scratch every time is slow and easy to skip,
and copying them into mm would drift as the repository changes.

So mm keeps a reference, never a copy: each rule file's path, what kind of rule
it is, and its git blob id at the remote default branch's tip, plus the blob the
manager last read and a one-line note on what the file governs. A scan is one
``git ls-tree`` over that tip. It reads trees only, never file contents, so it
works on sparse, shallow and partial clones and never touches the working tree.
File contents are read only to show the diff of a file whose blob changed since
it was last read.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from middle_manager import repos
from middle_manager.state import init_db, store

# --------------------------------------------------------------------------- #
# Which paths are rule files
# --------------------------------------------------------------------------- #

#: Every rule-file pattern, in one place: ``(kind, regex over the repo-relative
#: path)``. The first match wins. Extend it here; nothing else needs to change.
#: ``(?i:...)`` makes one part case-insensitive. ``AGENTS.md`` and ``CLAUDE.md``
#: stay exact, because harnesses load exactly those names and a ``docs/agents.md``
#: is usually a page about agents, not instructions to them.
RULE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("instructions", r"(?:.*/)?(?:AGENTS|CLAUDE)\.md"),
    ("instructions", r"\.cursorrules"),
    ("instructions", r"\.cursor/rules/.+"),
    ("instructions", r"\.github/(?i:copilot-instructions\.md)"),
    ("instructions", r"\.github/instructions/.+"),
    ("instructions", r"\.claude/rules/.+"),
    ("contributing", r"(?:\.github/|docs/)?(?i:contributing)[^/]*"),
    ("ownership", r"(?:\.github/|docs/)?CODEOWNERS"),
    ("review", r"\.github/(?i:pull_request_template)[^/]*(?:/.+)?"),
    ("review", r"\.agents/review/.+"),
    ("ci", r"\.github/workflows/.+"),
    ("hooks", r"\.pre-commit-config\.ya?ml"),
    ("hooks", r"\.githooks/.+"),
    ("harness-settings", r"\.claude/settings\.json"),
    ("skill", r"\.claude/(?:commands|agents)/.+"),
    ("skill", r"\.agents/skills/(?:.+/)?SKILL\.md"),
    ("decision-record", r"docs?/(?:.+/)?(?i:adrs?|decisions)/.+"),
)

KINDS = tuple(dict.fromkeys(kind for kind, _pattern in RULE_PATTERNS))

# One alternation, one match per path: a scan of a large monorepo's tree stays a
# single regex pass, not one pass per pattern.
_MATCHER = re.compile(
    "|".join(f"(?P<p{i}>{pattern})" for i, (_kind, pattern) in enumerate(RULE_PATTERNS))
)

NEW = "new"
CHANGED = "changed since read"
UNCHANGED = "unchanged"
REMOVED = "removed"
#: How the report orders files: what needs reading first.
STATE_ORDER = (CHANGED, NEW, REMOVED, UNCHANGED)
#: The most diff lines shown for one changed file.
DIFF_LINE_CAP = 80
#: The most files the brief's environment line names before it says "and N more".
BRIEF_FILE_CAP = 30


def classify(path: str) -> str | None:
    """The kind of rule ``path`` holds, or None when it is not a rule file."""
    match = _MATCHER.fullmatch(path)
    if match is None or match.lastgroup is None:
        return None
    return RULE_PATTERNS[int(match.lastgroup[1:])][0]


def rule_files_at(local_path: str, commit: str) -> dict[str, tuple[str, str]]:
    """Every rule file in ``commit``'s tree, as ``{path: (kind, blob)}``.

    One ``git ls-tree`` call. It lists the tree with each file's blob id and reads
    no file contents, so it costs the same on a sparse, shallow or partial clone.
    """
    proc = subprocess.run(
        ["git", "-C", local_path, "ls-tree", "-r", "-z", "--full-tree", commit],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        why = proc.stderr.decode(errors="replace").strip() or "git ls-tree failed"
        raise repos.RepoError(f"could not list the tree at {commit[:8]}: {why}")
    found: dict[str, tuple[str, str]] = {}
    for entry in proc.stdout.decode(errors="replace").split("\0"):
        meta, _tab, path = entry.partition("\t")
        parts = meta.split()
        if len(parts) != 3 or parts[1] != "blob":
            continue
        kind = classify(path)
        if kind is not None:
            found[path] = (kind, parts[2])
    return found


# --------------------------------------------------------------------------- #
# The index
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(UTC).isoformat()


def scan(conn: sqlite3.Connection, repo_row, commit: str) -> None:
    """Rebuild ``repo_row``'s rule-file index from ``commit``'s tree.

    A file seen for the first time starts unread. A file whose blob moved keeps the
    blob it was last read at, so the report can show what changed since. A file no
    longer in the tree is marked removed (until it is marked read, which drops it).
    """
    repo_id = int(repo_row["id"])
    found = rule_files_at(repo_row["local_path"], commit)
    now = _now()
    for path, (kind, blob) in found.items():
        conn.execute(
            """
            INSERT INTO repo_rule_files
                (repo_id, path, kind, blob, scanned_commit, scanned_at, removed_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT (repo_id, path) DO UPDATE SET
                kind = excluded.kind,
                blob = excluded.blob,
                scanned_commit = excluded.scanned_commit,
                scanned_at = excluded.scanned_at,
                removed_at = NULL
            """,
            (repo_id, path, kind, blob, commit, now),
        )
    known = conn.execute(
        "SELECT path FROM repo_rule_files WHERE repo_id = ? AND removed_at IS NULL", (repo_id,)
    ).fetchall()
    for row in known:
        if row["path"] not in found:
            conn.execute(
                "UPDATE repo_rule_files SET removed_at = ?, scanned_commit = ?, scanned_at = ? "
                "WHERE repo_id = ? AND path = ?",
                (now, commit, now, repo_id, row["path"]),
            )
    conn.execute("UPDATE repos SET rules_commit = ? WHERE id = ?", (commit, repo_id))
    conn.commit()


def _state(row) -> str:
    if row["removed_at"]:
        return REMOVED
    if not row["read_blob"]:
        return NEW
    return UNCHANGED if row["read_blob"] == row["blob"] else CHANGED


def _rows(conn: sqlite3.Connection, repo_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM repo_rule_files WHERE repo_id = ? ORDER BY path", (repo_id,)
        ).fetchall()
    )


def counts(conn: sqlite3.Connection, repo_id: int) -> dict[str, int]:
    """How many indexed rule files are in each state. Reads the database only."""
    tally = dict.fromkeys(STATE_ORDER, 0)
    for row in _rows(conn, repo_id):
        tally[_state(row)] += 1
    return tally


def summary_line(conn: sqlite3.Connection, repo_row) -> str:
    """One line on a repo's rule files since last read, for sync, add and list."""
    name = repo_row["name"]
    tally = counts(conn, int(repo_row["id"]))
    total = sum(tally.values())
    if total and tally[NEW] == total:
        return (
            f"rules: {total} file{'s' if total != 1 else ''} indexed, none read yet "
            f"(see `mm repo rules {name}`)"
        )
    parts = [f"{tally[state]} {label}" for state, label in _SUMMARY_LABELS if tally[state]]
    if parts:
        return f"rules: {', '.join(parts)} since last read (see `mm repo rules {name}`)"
    if total:
        return f"rules: {total} file{'s' if total != 1 else ''}, all read and unchanged"
    if repo_row["rules_commit"]:
        return "rules: no rule files found"
    return f"rules: not indexed yet (run `mm repo rules {name}`)"


_SUMMARY_LABELS = ((CHANGED, "changed"), (NEW, "new"), (REMOVED, "removed"))


def brief_line(conn: sqlite3.Connection, repo_row) -> str | None:
    """The environment block's line naming the repo's rule files as ``path@blob``.

    None when the repo has no index yet or no rule files. No file contents: just
    enough for the worker and the reviewers to tell whether a rule moved under them.
    """
    if repo_row is None or "id" not in repo_row.keys():  # noqa: SIM118 - sqlite3.Row
        return None
    rows = [r for r in _rows(conn, int(repo_row["id"])) if not r["removed_at"]]
    if not rows:
        return None
    shown = [f"`{r['path']}@{r['blob'][:7]}`" for r in rows[:BRIEF_FILE_CAP]]
    more = f", and {len(rows) - BRIEF_FILE_CAP} more" if len(rows) > BRIEF_FILE_CAP else ""
    commit = repo_row["rules_commit"] if "rules_commit" in repo_row.keys() else None  # noqa: SIM118
    at = f" at `{commit[:8]}`" if commit else ""
    return (
        f"- **This repository's own rule files{at}** (path@blob): {', '.join(shown)}{more}. "
        "Read the ones that cover your change. If one of them changes while you work, say so "
        "in your report."
    )


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


@dataclass
class RuleFile:
    path: str
    kind: str
    blob: str
    state: str
    note: str | None = None
    read_blob: str | None = None
    read_at: str | None = None
    lines_added: int | None = None
    lines_removed: int | None = None
    #: The unified diff since the blob last read, capped at :data:`DIFF_LINE_CAP` lines.
    diff: str | None = None


@dataclass
class RulesReport:
    repo: str
    commit: str
    remote: str
    branch: str
    behind: int | None
    fetched: bool
    files: list[RuleFile] = field(default_factory=list)
    summary: str = ""
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def blob_diff(local_path: str, old: str, new: str) -> tuple[str | None, int, int, str | None]:
    """``(diff, lines added, lines removed, why it failed)`` between two blobs.

    The diff drops git's header lines (they name blob ids, not the file) and keeps
    at most :data:`DIFF_LINE_CAP` lines; the counts cover the whole diff.
    """
    proc = subprocess.run(
        ["git", "-C", local_path, "diff", "--no-color", "--no-ext-diff", "-U3", old, new],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if proc.returncode not in (0, 1):
        return None, 0, 0, proc.stderr.strip() or "git diff failed"
    lines = proc.stdout.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("@@")), len(lines))
    body = lines[start:]
    added = sum(1 for line in body if line.startswith("+"))
    removed = sum(1 for line in body if line.startswith("-"))
    shown = body[:DIFF_LINE_CAP]
    if len(body) > DIFF_LINE_CAP:
        shown.append(f"... ({len(body) - DIFF_LINE_CAP} more diff lines)")
    return "\n".join(shown), added, removed, None


def report_files(conn: sqlite3.Connection, repo_row) -> list[RuleFile]:
    """Every indexed rule file with its state; a changed one carries its diff since read."""
    files = []
    for row in _rows(conn, int(repo_row["id"])):
        item = RuleFile(
            path=row["path"],
            kind=row["kind"],
            blob=row["blob"],
            state=_state(row),
            note=row["note"],
            read_blob=row["read_blob"],
            read_at=row["read_at"],
        )
        if item.state == CHANGED:
            diff, added, removed, why = blob_diff(
                repo_row["local_path"], row["read_blob"], row["blob"]
            )
            item.diff = diff if why is None else f"(diff unavailable: {why})"
            if why is None:
                item.lines_added, item.lines_removed = added, removed
        files.append(item)
    files.sort(key=lambda f: (STATE_ORDER.index(f.state), f.path))
    return files


def check(name: str) -> RulesReport:
    """Fetch the remote default branch, re-scan the rule files at its tip, and report.

    Uses the same fetch ``mm repo sync`` does (shallow and sparse aware) but moves
    no branch and touches no file in the base clone. When the fetch fails, the
    report says so and scans the tip from the last fetch instead.
    """
    conn = init_db()
    row = store.get_repo(conn, name)
    if row is None:
        raise repos.RepoError(f"repo {name!r} is not registered")
    local_path = row["local_path"]
    notes: list[str] = []
    fetched = True
    try:
        remote, branch, _forge_branch = repos.fetch_default_branch(row)
    except repos.RepoError as exc:
        fetched = False
        remote = (
            repos.FORGE_REMOTE if repos.remote_url(local_path, repos.FORGE_REMOTE) else "origin"
        )
        branch = repos.recorded_default_branch(conn, int(row["id"]))
        notes.append(f"could not fetch, so this is the remote tip from the last fetch: {exc}")
    tip = repos.remote_tip(local_path, remote, branch) or row["base_sha"]
    if not tip:
        raise repos.RepoError(f"{name}: no {remote}/{branch} in the base clone to scan")
    behind = repos.commits_behind(local_path, branch, tip)
    if fetched:
        store.record_fetch(conn, name, behind=behind)
    scan(conn, row, tip)
    row = store.get_repo(conn, name)
    return RulesReport(
        repo=name,
        commit=tip,
        remote=remote,
        branch=branch,
        behind=behind,
        fetched=fetched,
        files=report_files(conn, row),
        summary=summary_line(conn, row),
        notes=notes,
    )


def render(report: RulesReport) -> str:
    """The report as plain text, what needs reading first."""
    where = f"{report.remote}/{report.branch}"
    lines = [
        f"{report.repo}: {len(report.files)} rule file(s) at {where} {report.commit[:8]}; "
        f"the base clone is {repos.describe_behind(report.behind, where=where)}"
    ]
    lines.extend(f"  {note}" for note in report.notes)
    width = max((len(f.path) for f in report.files), default=0)
    for f in report.files:
        detail = f"{f.state:<18}  {f.path:<{width}}  {f.kind:<16}  {f.blob[:7]}"
        if f.state == CHANGED and f.read_blob:
            counted = (
                f"+{f.lines_added} -{f.lines_removed} lines " if f.lines_added is not None else ""
            )
            detail += f"  {counted}since {f.read_blob[:7]}"
        lines.append(f"  {detail}")
        if f.note:
            lines.append(f"      note: {f.note}")
        if f.diff:
            lines.extend(f"      | {line}" for line in f.diff.splitlines())
    lines.append(report.summary)
    if any(f.state != UNCHANGED for f in report.files):
        lines.append(
            f"After reading, record it: `mm repo rules {report.repo} --read PATH ...` (or "
            f'`--read-all`), and say what a file governs with `--note PATH "TEXT"`.'
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Recording what the manager read
# --------------------------------------------------------------------------- #


def _clean_path(path: str) -> str:
    text = path.strip()
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


def _require(conn: sqlite3.Connection, name: str):
    row = store.get_repo(conn, name)
    if row is None:
        raise repos.RepoError(f"repo {name!r} is not registered")
    return row


def _indexed(conn: sqlite3.Connection, repo_row, paths: list[str]) -> dict[str, sqlite3.Row]:
    by_path = {r["path"]: r for r in _rows(conn, int(repo_row["id"]))}
    missing = [p for p in paths if p not in by_path]
    if missing:
        raise repos.RepoError(
            f"not in {repo_row['name']}'s rule-file index: {', '.join(missing)}. "
            f"`mm repo rules {repo_row['name']}` lists the files it knows."
        )
    return {p: by_path[p] for p in paths}


def mark_read(name: str, paths: list[str] | None) -> list[str]:
    """Record that the manager read ``paths`` (None: every indexed file) at their indexed blob.

    The blob is the one the last scan listed, the version the manager was shown.
    A removed file that is marked read leaves the index. Nothing changes when any
    path is unknown.
    """
    conn = init_db()
    row = _require(conn, name)
    wanted = (
        [r["path"] for r in _rows(conn, int(row["id"]))]
        if paths is None
        else list(dict.fromkeys(_clean_path(p) for p in paths))
    )
    indexed = _indexed(conn, row, wanted)
    now = _now()
    done = []
    for path, item in indexed.items():
        if item["removed_at"]:
            conn.execute(
                "DELETE FROM repo_rule_files WHERE repo_id = ? AND path = ?", (row["id"], path)
            )
            done.append(f"{path}: removed from the repository, dropped from the index")
        else:
            conn.execute(
                "UPDATE repo_rule_files SET read_blob = blob, read_at = ? "
                "WHERE repo_id = ? AND path = ?",
                (now, row["id"], path),
            )
            done.append(f"{path}@{item['blob'][:7]}: marked read")
    conn.commit()
    return done


def set_note(name: str, path: str, text: str) -> str:
    """Store the one-line note on what ``path`` governs; empty text clears it."""
    conn = init_db()
    row = _require(conn, name)
    path = _clean_path(path)
    _indexed(conn, row, [path])
    note = " ".join(text.split()) or None
    conn.execute(
        "UPDATE repo_rule_files SET note = ? WHERE repo_id = ? AND path = ?",
        (note, row["id"], path),
    )
    conn.commit()
    return f"{path}: note {'set' if note else 'cleared'}"
