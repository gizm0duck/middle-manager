"""SQLite schema and connection management.

The schema is created idempotently and versioned via ``PRAGMA user_version`` so
future milestones can migrate forward. WAL mode and foreign keys are enabled for
concurrent supervisor/runner access.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from middle_manager.paths import db_path

SCHEMA_VERSION = 39

_SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    origin TEXT NOT NULL,
    local_path TEXT NOT NULL,
    default_branch TEXT,
    base_sha TEXT,
    forge_url TEXT,
    -- Opt-in, per repo: a command to run in a fresh worktree before the worker
    -- starts, and a path to a virtualenv in the base clone worth reusing.
    provision_command TEXT,
    provision_venv TEXT,
    -- Where this repo keeps its database migrations, so dispatch and review can
    -- see two tasks adding one off the same head. Unset means the default glob.
    migrations_glob TEXT,
    -- The environment block a worker is handed at dispatch (issue #60): whether
    -- this repo runs a per-task compose stack (and which file), the base the
    -- task's database port is derived from, whether the pre-push hook runs the
    -- full suite, the scoped local gate, who owns the full suite, and where
    -- receipts go inside the worktree. All optional; unset reads as the default.
    compose_stack TEXT,
    db_port_base INTEGER,
    -- The variable name the port travels under in make overrides and the root
    -- .env (default DB_PORT; acme-backend uses APP_DB_PORT).
    db_port_variable TEXT,
    push_hook_runs_full_suite INTEGER,
    local_gate TEXT,
    full_suite_owner TEXT,
    evidence_dir TEXT,
    db_url_template TEXT,
    test_db_url_template TEXT,
    source_line_ceiling INTEGER,
    needs_elevated_localhost INTEGER,
    -- The repository's own file-name patterns for the secret-file gates,
    -- comma-separated, applied after the config's ("!name" exempts one).
    secret_names TEXT,
    -- Set when the repository has no CI at all, so `mm stack merge` may land a
    -- layer that has no checks. Unset: no checks means CI has not reported yet.
    no_ci INTEGER,
    -- Sparse checkout: a JSON list of cone directories the base clone and every
    -- leased worktree materialize (an empty list is root files only). NULL: the
    -- whole repository, as before.
    sparse_paths TEXT,
    -- How fresh the base clone is (issue #147): how many commits its default
    -- branch was behind the remote tip at the last fetch (NULL: not counted,
    -- for example when a shallow clone's history cannot reach back that far),
    -- and when that fetch happened.
    behind_count INTEGER,
    fetched_at TEXT,
    -- The commit whose tree the rule-file index below was last built from.
    rules_commit TEXT,
    -- The forge check's time budget in seconds, at a turn's end and at a launch
    -- (`mm repo set --forge-check-seconds`). NULL: the default, never stored, so a
    -- later change of the default reaches every repository that chose none.
    forge_check_seconds INTEGER,
    -- Which other refs of the forge the end-of-turn check judges: 'own' is the
    -- task's branch and the default branch only, for a repository whose every
    -- ref is too many to judge. NULL: every ref, as before.
    forge_refs TEXT,
    created_at TEXT NOT NULL
);

-- Where a registered repository keeps its own rules (issue #148): AGENTS.md,
-- CONTRIBUTING, CODEOWNERS, CI workflows, hooks and the like. A reference, never
-- a copy: the path, what kind of rule it is, and its git blob id at the commit
-- scanned. ``read_blob`` is the blob the manager last read, so a later scan can
-- say which files changed since then. ``note`` is the manager's one line on what
-- the file governs. ``removed_at`` is set when the file left the tree.
CREATE TABLE IF NOT EXISTS repo_rule_files (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    blob TEXT NOT NULL,
    note TEXT,
    read_blob TEXT,
    read_at TEXT,
    scanned_commit TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    removed_at TEXT,
    PRIMARY KEY (repo_id, path)
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    objective TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'requested',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    repo_id INTEGER REFERENCES repos(id),
    role TEXT NOT NULL DEFAULT 'implementer',
    title TEXT NOT NULL,
    contract_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'requested',
    provider TEXT,
    model TEXT,
    reasoning TEXT,
    base_sha TEXT,
    branch TEXT,
    worktree_path TEXT,
    lease_id TEXT,
    stacked_on TEXT,
    stacked_on_task INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    prior_attempt_task INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    merged_sha TEXT,
    merged_at TEXT,
    ends_at TEXT NOT NULL DEFAULT 'done',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Small facts a worker or the manager attaches to a task that the schema does not
-- model: the name of the compose stack the task brought up, and whatever comes
-- next. Read at teardown, so a task's side effects can be found after it ends.
CREATE TABLE IF NOT EXISTS task_env (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (task_id, key)
);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, depends_on)
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    provider_session_id TEXT,
    start_token TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    acked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run_seq ON events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_task_kind ON events(task_id, kind);
-- Schema 39: the events of one kind, in id order (read backwards for newest
-- first). `mm health`, `mm status` and the heartbeat read a handful of rare kinds
-- (worker pushes, owed forge checks, unchecked merges) out of hundreds of
-- thousands of events; without it each read scanned the whole table. Ascending,
-- so a read of one kind with no ORDER BY still comes back oldest first, as the
-- table scan returned it.
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, id);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    rationale TEXT,
    scope TEXT NOT NULL DEFAULT 'task',
    author TEXT NOT NULL DEFAULT 'user',
    standing INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT,
    context TEXT,
    invalidated_at TEXT,
    superseded_by INTEGER REFERENCES decisions(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    model TEXT,
    reasoning TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    verdict TEXT NOT NULL,
    findings TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);

-- The manager's review of a worker's plan note, bound to that note's event id.
-- ``checked`` is a JSON list of {claim, evidence}: what the manager verified,
-- not what the worker asserted. ``delivered_at`` is set when a resume carried
-- the message or findings to the worker.
CREATE TABLE IF NOT EXISTS plan_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    progress_event_id INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    checked TEXT NOT NULL,
    message TEXT,
    findings TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_plan_reviews_task ON plan_reviews(task_id, progress_event_id);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    session_state TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leases (
    id TEXT PRIMARY KEY,
    repo_id INTEGER REFERENCES repos(id) ON DELETE SET NULL,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    branch TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    base_sha TEXT,
    backend TEXT NOT NULL DEFAULT 'git',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    released_at TEXT
);

CREATE TABLE IF NOT EXISTS runners (
    id TEXT PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    pid INTEGER,
    provider TEXT,
    session_id TEXT,
    status TEXT NOT NULL DEFAULT 'starting',
    started_at TEXT NOT NULL,
    heartbeat_at TEXT,
    exit_code INTEGER,
    result_recorded INTEGER NOT NULL DEFAULT 0,
    superseded_at TEXT,
    supersede_reason TEXT,
    -- The worker process's start time, read at launch: proof, later, that the
    -- pid is still this worker before anything signals it (supervisor/procs.py).
    pid_started TEXT,
    -- `finishing` from the moment the worker's output ends until the turn is
    -- recorded (commit, push, verdict); `phase_at` is refreshed while it lasts,
    -- so a reader without the runner thread can tell finishing from vanished.
    phase TEXT,
    phase_at TEXT,
    -- The supervisor process recording a `finishing` turn (its pid and start
    -- time). A row whose owner is not running is an orphan, not finishing.
    phase_owner_pid INTEGER,
    phase_owner_started TEXT,
    -- The status a stop retired this runner for (`closed`): its turn's ending
    -- is then "the task is over", not "a newer session took it over".
    supersede_ending TEXT
);

CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    blocked_on TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    done_at TEXT,
    -- Why a todo was closed by mm rather than by hand: the task or run it was
    -- linked to ended (issue #153). Unset for a todo the manager closed itself.
    closed_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_todos_status ON todos(status, position, id);

-- What the manager keeps in mind between sessions (issue #153, memory_items.py).
-- A ``note`` serves one piece of work and retires itself: ``retire_when`` is its
-- condition (date:, task:, run:, plan:, pr:, once or manual) and ``expires_at``
-- the latest it stays active. A ``learning`` changes how the manager works for
-- this installation, one repository or one workflow (``scope``), and holds until
-- it is replaced, retired or promoted into the runtime. Nothing is deleted: an
-- item that stops loading keeps its row, and `mm memory archive` searches them.
-- ``body`` holds the full text of a long note (a handoff snapshot); it is never
-- loaded. ``announced_at`` is when the heartbeat said a note expired.
CREATE TABLE IF NOT EXISTS memory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('note', 'learning')),
    text TEXT NOT NULL,
    body TEXT,
    scope TEXT NOT NULL DEFAULT 'installation',
    retire_when TEXT,
    expires_at TEXT,
    source TEXT,
    why TEXT,
    quote TEXT,
    evidence TEXT,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'retired', 'superseded', 'promoted')),
    supersedes_id INTEGER REFERENCES memory_items(id) ON DELETE SET NULL,
    promoted_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retired_at TEXT,
    retired_reason TEXT,
    loaded_count INTEGER NOT NULL DEFAULT 0,
    announced_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_memory_items_status ON memory_items(kind, status, scope);

-- The newest comment (or event) timestamp the manager has processed on an
-- external record — a ticket URL or id — so a sweep asks only for what is newer
-- and an empty sweep costs one list call, not a re-read. Same shape `mm watch`
-- keeps per pull request, for records the harness does not own.
CREATE TABLE IF NOT EXISTS watermarks (
    key TEXT PRIMARY KEY,
    watermark TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS assessment_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready',
    window_start TEXT,
    window_end TEXT NOT NULL,
    evidence TEXT NOT NULL,
    summary TEXT,
    strengths TEXT,
    weaknesses TEXT,
    user_response TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    aligned_at TEXT
);

CREATE TABLE IF NOT EXISTS improvement_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assessment_id INTEGER NOT NULL REFERENCES assessment_cycles(id) ON DELETE CASCADE,
    description TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'practice',
    observation TEXT,
    likely_cause TEXT,
    baseline TEXT,
    target TEXT,
    measurement TEXT,
    requires_approval INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'proposed',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assessment_cycles_status
    ON assessment_cycles(status, created_at);
CREATE INDEX IF NOT EXISTS idx_improvement_actions_assessment
    ON improvement_actions(assessment_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_assessment
    ON assessment_cycles ((status IN ('ready', 'awaiting_user')))
    WHERE status IN ('ready', 'awaiting_user');

-- The deck: every call waiting on the user, one card each (see deck.py). A row
-- is either a card the manager authored with `mm card add`, or the user's answer
-- to a card derived from other state (a todo blocked on the user, an assessment
-- awaiting alignment), keyed by that card's stable key so it is not shown again.
-- ``options`` is a JSON list of {value, label, description, recommended,
-- as_built}; ``prior_body`` keeps the body a revision replaced.
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    prior_body TEXT,
    options TEXT NOT NULL DEFAULT '[]',
    repo TEXT,
    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    asked TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    answer TEXT,
    written TEXT,
    note TEXT,
    decision_id INTEGER REFERENCES decisions(id) ON DELETE SET NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    answered_at TEXT,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_cards_status ON cards(status, created_at);

-- A worker's final report (see final_report.py): five sections and seven risk
-- ratings, bound to the worktree head it was filed at. Delivery refuses unless
-- one is bound to the approved head. ``sections`` is a JSON object keyed by
-- heading; ``ratings`` a JSON object keyed by axis, each {level, reason};
-- ``figures`` a JSON list of before/after pictures copied under MM_HOME.
CREATE TABLE IF NOT EXISTS final_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    head_sha TEXT NOT NULL,
    body TEXT NOT NULL,
    sections TEXT NOT NULL,
    ratings TEXT NOT NULL,
    figures TEXT NOT NULL DEFAULT '[]',
    added INTEGER,
    removed INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_final_reports_task ON final_reports(task_id, head_sha);

-- The manager's change to a worker's risk rating, made with `mm review approve
-- --risk`. The worker's own rating stays on the report; this row says who moved
-- which axis from what to what, and why.
CREATE TABLE IF NOT EXISTS risk_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    report_id INTEGER NOT NULL REFERENCES final_reports(id) ON DELETE CASCADE,
    review_id INTEGER REFERENCES reviews(id) ON DELETE SET NULL,
    axis TEXT NOT NULL,
    worker_level TEXT NOT NULL,
    level TEXT NOT NULL,
    reason TEXT NOT NULL,
    adjusted_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_risk_adjustments_report ON risk_adjustments(report_id, id);

-- A plan split into several parts (see plan_parts.py). ``spec`` is the validated
-- plan as JSON (parts, user steps, each part's brief copied under MM_HOME), so an
-- edit to the source file after `mm plan add` changes nothing. ``status`` is
-- proposed (on the deck), approved, saved (for later), abandoned or superseded.
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',
    spec TEXT NOT NULL,
    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    decision_id INTEGER REFERENCES decisions(id) ON DELETE SET NULL,
    supersedes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_at TEXT
);

-- One part of an approved plan: waiting, ready (its needs are met but its start
-- was refused or has not run yet), starting (claimed by one dispatcher),
-- dispatched (linked to its task) or done (its task merged). ``last_error`` is
-- what the last refused start said.
CREATE TABLE IF NOT EXISTS plan_parts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    part TEXT NOT NULL,
    position INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting',
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    last_error TEXT,
    claimed_at TEXT,
    started_at TEXT,
    done_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (plan_id, part)
);

-- A step only the user can do: waiting (not asked yet), asked (its card is on
-- the deck), done, or refused (the user said they cannot).
CREATE TABLE IF NOT EXISTS plan_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    step TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting',
    card_key TEXT,
    asked_at TEXT,
    done_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (plan_id, step)
);

-- The Command Center (see command_center/): a local web app over this state.
-- ``app_meta`` holds small facts the app shows: when the manager last ran a
-- manager-side command, the Slack connection state and when it last synced.
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL
);

-- Something the user did in the browser that the manager has to act on: a card
-- answered, a comment on a proposal, a reply drafted or sent. Each also raised an
-- event of the same ``kind``. ``ack`` is the exact command that handles it;
-- ``seen_at`` is when `mm app pending` last showed it, ``handled_at`` when it
-- was handled.
CREATE TABLE IF NOT EXISTS app_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    summary TEXT NOT NULL,
    ack TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    event_id INTEGER,
    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    seen_at TEXT,
    handled_at TEXT,
    handled_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_app_requests_open ON app_requests(handled_at, id);

-- A write-up the manager made for the user to read and comment on (`mm doc
-- add`): a proposal (asks for a review) or a document (a brief to read).
-- ``sections`` is a JSON list of {slug, heading, html, hash, changed_revision};
-- ``styles`` the source page's own <style> blocks, for a full HTML page;
-- ``viewed_revision`` is the revision the user last opened, so a revision marks
-- the sections that changed since.
CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'proposal',
    format TEXT NOT NULL,
    sections TEXT NOT NULL,
    styles TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    viewed_revision INTEGER NOT NULL DEFAULT 0,
    viewed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES docs(id) ON DELETE CASCADE,
    -- A proposal's section slug; 'page' for a comment on a document.
    section TEXT NOT NULL,
    -- On a document: the data-mm-anchor of the element commented on, and the
    -- text the user picked there (or the start of that element's text).
    anchor TEXT,
    quote TEXT,
    body TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    read_at TEXT,
    resolved_at TEXT,
    resolution TEXT
);

-- A map the manager drew for the user (`mm map add`): pieces in lanes, the
-- arrows between them and the walks through them. ``spec`` is the validated JSON
-- the manager wrote; ``node_changes`` is a JSON object of node id -> the revision
-- that last changed it, so the app marks what changed since ``viewed_revision``.
CREATE TABLE IF NOT EXISTS maps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    spec TEXT NOT NULL,
    node_changes TEXT NOT NULL DEFAULT '{}',
    revision INTEGER NOT NULL DEFAULT 1,
    viewed_revision INTEGER NOT NULL DEFAULT 0,
    viewed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Every spec a map has had, so a revision never loses the one before it.
CREATE TABLE IF NOT EXISTS map_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    spec TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (map_id, revision)
);

CREATE TABLE IF NOT EXISTS map_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id INTEGER NOT NULL REFERENCES maps(id) ON DELETE CASCADE,
    node TEXT NOT NULL,
    body TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    read_at TEXT,
    resolved_at TEXT,
    resolution TEXT
);

-- One run of a routine (`mm routine run`, or the Run button in the app). The
-- routine itself is a folder under <MM_HOME>/routines/; the run's files are in
-- ``run_dir``. ``steps`` is a JSON list of {id, type, status, started_at,
-- seconds, exit_code}; ``current_step`` is where a waiting run resumes.
-- ``period`` is the week a weekly routine's run built (its first day), so the
-- schedule never builds it twice; ``slot`` is what a scheduled start claimed
-- (unique per routine, see the index made in _migrate), so two heartbeats start
-- it once. (No comment inside the column list: SQLite keeps it in the stored
-- table text, and 3.46 then fails a later ALTER TABLE ... DROP COLUMN.)
CREATE TABLE IF NOT EXISTS routine_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    routine TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE,
    started_by TEXT NOT NULL DEFAULT 'cli',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    duration_s REAL,
    steps TEXT NOT NULL DEFAULT '[]',
    current_step INTEGER NOT NULL DEFAULT 0,
    inputs TEXT NOT NULL DEFAULT '{}',
    tokens INTEGER,
    cost REAL,
    model TEXT,
    summary TEXT,
    output_path TEXT,
    run_dir TEXT NOT NULL,
    error TEXT,
    request_id INTEGER,
    period TEXT,
    slot TEXT
);
CREATE INDEX IF NOT EXISTS routine_runs_by_routine ON routine_runs (routine, started_at);

-- A routine the manager offered the user on the deck (`mm routine suggest`),
-- one row per fingerprint of its title, so an offer is never made twice.
CREATE TABLE IF NOT EXISTS routine_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    why TEXT NOT NULL,
    draft TEXT NOT NULL,
    card_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    routine TEXT,
    offers INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    answered_at TEXT
);

-- Slack mentions waiting on the user's reply, pushed in by the manager session
-- (`mm inbox sync`); mm itself never talks to Slack. ``thread`` is a JSON list of
-- {sender, user_id, text, ts}; ``users`` a JSON object of user id -> display
-- name. ``state`` is open, sent or dropped.
CREATE TABLE IF NOT EXISTS inbox_items (
    id TEXT PRIMARY KEY,
    channel_id TEXT,
    channel_name TEXT,
    sender TEXT,
    sender_id TEXT,
    text TEXT NOT NULL DEFAULT '',
    permalink TEXT,
    thread TEXT NOT NULL DEFAULT '[]',
    users TEXT NOT NULL DEFAULT '{}',
    ts TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    draft TEXT,
    draft_at TEXT,
    draft_requested_at TEXT,
    send_text TEXT,
    send_requested_at TEXT,
    sent_ts TEXT,
    sent_at TEXT,
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- A workstream (command_center/workstreams.py): one piece of work the manager and
-- the user are coordinating on, grouping its tasks, runs, to-dos, write-ups and
-- outside links. The manager defines them with `mm workstream sync`; the user
-- never does. Whether one is active is worked out from what it links to, never
-- stored. ``retired_at`` is set when the manager says the work is over.
CREATE TABLE IF NOT EXISTS workstreams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    retired_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- What a workstream links to, in the order the manager gave: an in-app record
-- (``kind`` task, run, todo, doc, map, routine, card, inbox or note, and its id or
-- key in ``ref``) or an outside page (``kind`` 'url', with ``url`` and ``label``).
CREATE TABLE IF NOT EXISTS workstream_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workstream_id INTEGER NOT NULL REFERENCES workstreams(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT,
    url TEXT,
    label TEXT
);
CREATE INDEX IF NOT EXISTS idx_workstream_links_ref ON workstream_links(kind, ref);
CREATE INDEX IF NOT EXISTS idx_workstream_links_owner ON workstream_links(workstream_id, position);

-- What the Command Center's changes feed (command_center/changes.py) reads every
-- 15 seconds per open tab: the latest stamp of each kind, and the rows since one.
CREATE INDEX IF NOT EXISTS idx_inbox_first_seen ON inbox_items(first_seen_at);
CREATE INDEX IF NOT EXISTS idx_inbox_draft_at ON inbox_items(draft_at);
CREATE INDEX IF NOT EXISTS idx_docs_updated ON docs(updated_at);
CREATE INDEX IF NOT EXISTS idx_maps_updated ON maps(updated_at);
CREATE INDEX IF NOT EXISTS idx_doc_comments_resolved ON doc_comments(resolved_at);
CREATE INDEX IF NOT EXISTS idx_map_comments_resolved ON map_comments(resolved_at);
CREATE INDEX IF NOT EXISTS idx_routine_runs_finished ON routine_runs(finished_at);
CREATE INDEX IF NOT EXISTS idx_routine_runs_status ON routine_runs(status, updated_at);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = path or db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_column(conn: sqlite3.Connection, sql: str) -> None:
    """Run one ``ALTER TABLE ... ADD COLUMN``; a column already there counts as added.

    The column check and the ALTER are separate statements, so two connections
    opening an old database at once (two supervisor threads, or the supervisor
    and a CLI call) can both see the column missing. The loser's ALTER fails with
    "duplicate column name", which used to kill whatever thread was migrating; the
    column is there, which is all the migration wanted.
    """
    try:
        conn.execute(sql)
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc):
            raise


def _migrate(conn: sqlite3.Connection) -> None:
    """Forward-only column additions for databases created by earlier versions.

    ``CREATE TABLE IF NOT EXISTS`` never alters an existing table, so new columns
    on a pre-existing DB are added here. Additions are idempotent (guarded by
    ``PRAGMA table_info``) so this is safe to run on fresh databases too, and
    safe when two connections migrate at once (see :func:`_add_column`).
    """
    repo_cols = _column_names(conn, "repos")
    if "forge_url" not in repo_cols:
        # Where pull requests are opened. A repo registered from a local path has
        # a local `origin`, which is no forge at all: delivery could push but had
        # nowhere to open the PR (2026-09-04, acme-infra).
        _add_column(conn, "ALTER TABLE repos ADD COLUMN forge_url TEXT")
    task_cols = _column_names(conn, "tasks")
    if "stacked_on" not in task_cols:
        # The branch a stacked task started from; delivery targets it by default.
        _add_column(conn, "ALTER TABLE tasks ADD COLUMN stacked_on TEXT")
    if "stacked_on_task" not in task_cols:
        # The task this one is stacked on. A stack is a chain of tasks, not a
        # chain of branch names the manager has to remember.
        _add_column(conn, "ALTER TABLE tasks ADD COLUMN stacked_on_task INTEGER")
    if "prior_attempt_task" not in task_cols:
        # The ended task this one retries (issue #79): the worker is told how it
        # ended, and the assessment can count re-dispatches that carried it.
        _add_column(conn, "ALTER TABLE tasks ADD COLUMN prior_attempt_task INTEGER")
    if "ends_at" not in task_cols:
        # The phase at which the worker hands control back. Existing tasks retain
        # the historical behaviour: workers finish with a done report.
        _add_column(conn, "ALTER TABLE tasks ADD COLUMN ends_at TEXT NOT NULL DEFAULT 'done'")
    for col in ("merged_sha", "merged_at"):
        # Where the work landed. Set once, terminal: the heartbeat stops asking
        # the forge about a branch whose merge is already on the record.
        if col not in task_cols:
            _add_column(conn, f"ALTER TABLE tasks ADD COLUMN {col} TEXT")
    runner_cols = _column_names(conn, "runners")
    for col in ("superseded_at", "supersede_reason"):
        # A runner superseded by a resume must not stamp the task when it finally
        # exits: its late exit code belongs to a session nobody is waiting on.
        if col not in runner_cols:
            _add_column(conn, f"ALTER TABLE runners ADD COLUMN {col} TEXT")
    if "pid_started" not in runner_cols:
        # A row from before start times were kept proves nothing about its pid,
        # so nothing is signalled through it.
        _add_column(conn, "ALTER TABLE runners ADD COLUMN pid_started TEXT")
    for col, kind in (
        ("phase", "TEXT"),
        ("phase_at", "TEXT"),
        ("phase_owner_pid", "INTEGER"),
        ("phase_owner_started", "TEXT"),
        ("supersede_ending", "TEXT"),
    ):
        # A turn being recorded after its worker exited is not a vanished runner,
        # as long as the supervisor recording it is the one running now.
        if col not in runner_cols:
            _add_column(conn, f"ALTER TABLE runners ADD COLUMN {col} {kind}")
    repo_cols = _column_names(conn, "repos")
    for col in ("provision_command", "provision_venv"):
        # Opt-in worktree provisioning; a repo with neither set behaves as before.
        if col not in repo_cols:
            _add_column(conn, f"ALTER TABLE repos ADD COLUMN {col} TEXT")
    if "migrations_glob" not in repo_cols:
        # Where this repo's migrations live. Unset reads as the default glob, so
        # every already-registered repo gets the collision advisory for free.
        _add_column(conn, "ALTER TABLE repos ADD COLUMN migrations_glob TEXT")
    if "no_ci" not in repo_cols:
        # A repository with no CI; unset keeps "no checks yet" from reading as green.
        _add_column(conn, "ALTER TABLE repos ADD COLUMN no_ci INTEGER")
    if "sparse_paths" not in repo_cols:
        # Sparse checkout for a large repository; unset is a full checkout.
        _add_column(conn, "ALTER TABLE repos ADD COLUMN sparse_paths TEXT")
    for col, kind in (
        ("behind_count", "INTEGER"),
        ("fetched_at", "TEXT"),
        ("rules_commit", "TEXT"),
    ):
        # How far behind the base clone was at the last fetch, and the commit the
        # rule-file index was built from. Unset until the next sync or rules scan.
        if col not in repo_cols:
            _add_column(conn, f"ALTER TABLE repos ADD COLUMN {col} {kind}")
    if "forge_check_seconds" not in repo_cols:
        # Schema 37: the forge check's time budget; unset is the default.
        _add_column(conn, "ALTER TABLE repos ADD COLUMN forge_check_seconds INTEGER")
    if "forge_refs" not in repo_cols:
        # Schema 38: which other refs of the forge a check judges; unset judges every ref.
        _add_column(conn, "ALTER TABLE repos ADD COLUMN forge_refs TEXT")
    for col, kind in (
        ("compose_stack", "TEXT"),
        ("db_port_base", "INTEGER"),
        ("db_port_variable", "TEXT"),
        ("push_hook_runs_full_suite", "INTEGER"),
        ("local_gate", "TEXT"),
        ("full_suite_owner", "TEXT"),
        ("evidence_dir", "TEXT"),
        ("db_url_template", "TEXT"),
        ("test_db_url_template", "TEXT"),
        ("source_line_ceiling", "INTEGER"),
        ("needs_elevated_localhost", "INTEGER"),
        ("secret_names", "TEXT"),
    ):
        # The per-repo environment block (issue #60). Unset means the default, so
        # every already-registered repo gets the evidence-directory and local/CI
        # lines for free and declares a compose stack or a push hook when it has one.
        if col not in repo_cols:
            _add_column(conn, f"ALTER TABLE repos ADD COLUMN {col} {kind}")
    if "closed_reason" not in _column_names(conn, "todos"):
        # Why mm closed a todo itself: the work it was tied to ended (issue #153).
        _add_column(conn, "ALTER TABLE todos ADD COLUMN closed_reason TEXT")
    review_cols = _column_names(conn, "reviews")
    if "note" not in review_cols:
        # The reviewer's own words, bound to the SHA they read; delivery quotes them.
        _add_column(conn, "ALTER TABLE reviews ADD COLUMN note TEXT")
    if "delivered_at" not in review_cols:
        # When a resume carried a changes-requested review's findings to the worker
        # (issue #102); unset means the worker has not been told yet.
        _add_column(conn, "ALTER TABLE reviews ADD COLUMN delivered_at TEXT")
    doc_cols = _column_names(conn, "docs")
    if "kind" not in doc_cols:
        # Proposals ask for a review; documents are briefs to read. Every write-up
        # stored before the two were told apart was a proposal.
        _add_column(conn, "ALTER TABLE docs ADD COLUMN kind TEXT NOT NULL DEFAULT 'proposal'")
    if "styles" not in doc_cols:
        # A full HTML page's own stylesheet, carried into each section's frame.
        _add_column(conn, "ALTER TABLE docs ADD COLUMN styles TEXT")
    if "details" not in _column_names(conn, "cards"):
        # Why a question matters now, what waits on it and what it rests on.
        _add_column(conn, "ALTER TABLE cards ADD COLUMN details TEXT NOT NULL DEFAULT '{}'")
    comment_cols = _column_names(conn, "doc_comments")
    for col in ("anchor", "quote"):
        # A comment on a document is an annotation on one element of the page, not
        # on a section. Comments made before have neither and keep their section.
        if col not in comment_cols:
            _add_column(conn, f"ALTER TABLE doc_comments ADD COLUMN {col} TEXT")
    decision_cols = _column_names(conn, "decisions")
    for col in ("context", "invalidated_at"):
        if col not in decision_cols:
            _add_column(conn, f"ALTER TABLE decisions ADD COLUMN {col} TEXT")
    if "improvement_actions" in {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }:
        action_cols = _column_names(conn, "improvement_actions")
        for col in ("observation", "likely_cause", "measurement"):
            if col not in action_cols:
                _add_column(conn, f"ALTER TABLE improvement_actions ADD COLUMN {col} TEXT")
    run_cols = _column_names(conn, "routine_runs")
    for col in ("period", "slot"):
        if col not in run_cols:
            _add_column(conn, f"ALTER TABLE routine_runs ADD COLUMN {col} TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS routine_runs_slot ON routine_runs (routine, slot) "
        "WHERE slot IS NOT NULL"
    )
    if 0 < schema_version(conn) < 29:
        # Nothing used to change a run's status once it started, so every run read
        # "running" for good. Correct them once; from here each task change does it.
        # ``updated_at`` stays: the handoff orders runs by when work last happened.
        from middle_manager.state.store import RUN_STATUS_SQL

        conn.execute(
            f"UPDATE runs SET status = {RUN_STATUS_SQL} WHERE status IN ('requested', 'running') "
            "AND EXISTS (SELECT 1 FROM tasks t WHERE t.run_id = runs.id)"
        )
    conn.commit()


def init_db(path: Path | None = None) -> sqlite3.Connection:
    """Open the state database; create, migrate and stamp it only when it is behind.

    Every call used to run the schema script, the migration and the version
    stamp, which is a write transaction, including the supervisor's 100 ms
    waits: a reader queued behind every writer. A database already at
    :data:`SCHEMA_VERSION` is only read, so every schema change bumps it.
    """
    conn = connect(path)
    if schema_version(conn) == SCHEMA_VERSION:
        return conn
    conn.executescript(_SCHEMA)
    _migrate(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])
