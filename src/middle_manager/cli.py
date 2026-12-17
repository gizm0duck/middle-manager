"""The ``mm`` control-plane CLI.

Deterministic policy enforcement lives here and in the modules it calls; the
manager agent never enforces authority or ceilings itself. Subcommands are added
as milestones land. M1 provides: setup, config, doctor, repo, status, version.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path

from middle_manager import __version__
from middle_manager.lifecycle import TASK_STATUSES


def _cmd_version(args: argparse.Namespace) -> int:
    print(f"middle-manager {__version__}")
    return 0


def _cmd_hygiene_check(args: argparse.Namespace) -> int:
    from middle_manager import hygiene

    staged = args.staged or not (args.range or args.message_file or args.text_file)
    try:
        findings = hygiene.check(
            staged=staged,
            revision_range=args.range,
            message_file=args.message_file,
            text_files=args.text_file,
        )
    except hygiene.Unreadable as exc:
        print(f"hygiene: {exc}", file=sys.stderr)
        return 1
    if not findings:
        if not args.quiet:
            print("hygiene: no private information found")
        return 0
    print("hygiene: private information would leave this installation:", file=sys.stderr)
    for finding in findings:
        print(f"  {finding.render()}", file=sys.stderr)
    if any(f.line == 0 for f in findings):
        print(
            "Local state stays on this machine: unstage it with `git rm --cached <path>`.",
            file=sys.stderr,
        )
    print(
        "Middle Manager is public: describe the situation without the name, path or "
        'address (for example "a large monorepo"). A line that must keep it carries '
        "`hygiene: allow`. Private terms of your own go in "
        "<MM_HOME>/hygiene/private-terms.txt.",
        file=sys.stderr,
    )
    return 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    from middle_manager.setup.doctor import report

    text, failed = report(as_json=args.json)
    print(text)
    # A failed check (no supervisor running) is the exit code too, so a script sees it.
    return 1 if failed else 0


def _cmd_setup(args: argparse.Namespace) -> int:
    from middle_manager.config import ConfigError
    from middle_manager.paths import config_path
    from middle_manager.setup.wizard import run_setup

    overrides = _collect_overrides(args)
    kept = config_path().exists() and not args.reset
    new_home = _home_is_new()
    try:
        cfg = run_setup(non_interactive=args.non_interactive, overrides=overrides, reset=args.reset)
    except ConfigError as exc:
        print(f"setup failed: {exc}", file=sys.stderr)
        return 1
    if kept:
        changed = ", ".join(sorted(overrides)) or "nothing"
        print(
            f"kept the existing config; changed: {changed} "
            "(`mm setup --reset` rebuilds it from defaults)"
        )
    print(
        f"configured manager {cfg.manager.provider}/{cfg.manager.model}"
        f"@{cfg.manager.reasoning}; worker ceiling {cfg.worker.provider}/"
        f"{cfg.worker.max_model}@{cfg.worker.max_reasoning}, default "
        f"{cfg.worker.default_model}@{cfg.worker.default_reasoning}, "
        f"concurrency {cfg.worker.max_concurrent}; posture "
        f"{cfg.cost_posture}"
    )
    if cfg.forge.kind != "github":
        print(f"forge {cfg.forge.kind} (twg); check access with `mm doctor`")
    _setup_context_handoff(edit_statusline=args.statusline)
    _setup_shipped_routines(new_home=new_home)
    if not args.skip_tools:
        print("provisioning companion tools (treehouse, lavish-axi, gh-axi)…")
        _print_provision(_provision(force=False))
    return 0


def _home_is_new() -> bool:
    """A home is new when it holds nothing yet: no config, no database, no routines folder.

    Asked before setup writes anything. Any one of them means the home is in use,
    so a shipped schedule is installed paused there.
    """
    from middle_manager.command_center import routines
    from middle_manager.paths import config_path, db_path

    return not any(p.exists() for p in (config_path(), db_path(), routines.routines_dir()))


def _setup_shipped_routines(*, new_home: bool) -> None:
    """Install the routines Middle Manager ships that this home lacks; one line each.

    Only a new home gets a shipped schedule switched on; on an existing one a
    scheduled routine is installed paused, so setup never starts one unattended.
    Nothing here ends setup: a problem is one plain line, and setup carries on.
    """
    try:
        from middle_manager.command_center import routine_templates

        for outcome in routine_templates.install(enable_schedules=new_home):
            print(f"routine {outcome.line}")
    except Exception as exc:  # noqa: BLE001 - the routine step never stops setup
        detail = str(exc).replace("\n", " ") or type(exc).__name__
        print(f"routines: the shipped routines were not installed: {detail}")


def _setup_context_handoff(*, edit_statusline: bool) -> None:
    """Wire the low-context handoff: the harness hooks, then the status line's record."""
    from middle_manager.setup import harness_hooks, statusline

    for result in harness_hooks.ensure():
        error = result.get("error")
        if error == "refused":
            print(f"hooks and status line: not set up: {result['detail']}.", file=sys.stderr)
            return
        if error == "unwritable":
            print(
                f"hooks: could not write {result['path']} ({result['detail']}); it was left "
                "as it is (`mm doctor` lists what it lacks)",
                file=sys.stderr,
            )
        elif error:
            print(
                f"hooks: {result['path']} is not a settings file mm can merge into; left as "
                "it is (`mm doctor` lists what it lacks)",
                file=sys.stderr,
            )
        elif result.get("added"):
            print(f"hooks: added {', '.join(result['added'])} to {result['path']}")
    state = statusline.install(edit_script=edit_statusline)
    print(f"status line: {state.detail}")
    if state.line:
        print(f"  {state.line}")


def _provision(*, force: bool, names: list[str] | None = None) -> list:
    from middle_manager.paths import ensure_layout
    from middle_manager.setup.provision import provision_all

    ensure_layout()
    return provision_all(names=names, force=force)


def _print_provision(results: list) -> None:
    glyph = {"installed": "+", "present": "=", "skipped": "-", "failed": "x"}
    for r in results:
        ver = f" {r.version}" if r.version else ""
        detail = f" — {r.detail}" if r.detail else ""
        print(f"  [{glyph.get(r.status, '?')}] {r.name}{ver}: {r.status}{detail}")


def _cmd_tools(args: argparse.Namespace) -> int:
    if args.tools_cmd == "install":
        results = _provision(force=args.force, names=args.names or None)
        _print_provision(results)
        return 0 if all(r.status != "failed" for r in results) else 1
    if args.tools_cmd == "status":
        from middle_manager.setup.discovery import discover

        for c in discover()["companions"]:
            state = "available" if c["available"] else "missing"
            ver = f" {c['version']}" if c.get("version") else ""
            detail = f" ({c['detail']})" if c.get("detail") else ""
            print(f"  {c['name']:<11}{ver:<10} {state}{detail}")
        return 0
    print("no tools subcommand given", file=sys.stderr)
    return 2


def _cmd_config(args: argparse.Namespace) -> int:
    from middle_manager.config import ConfigError, load_config
    from middle_manager.setup.wizard import config_authority, config_models

    try:
        if args.config_cmd == "show":
            cfg = load_config()
            print(json.dumps(cfg.to_dict(), indent=2))
            return 0
        if args.config_cmd == "models":
            cfg = config_models(_collect_overrides(args))
            print(
                f"updated models: manager {cfg.manager.model}, "
                f"worker default {cfg.worker.default_model}@{cfg.worker.default_reasoning}, "
                f"ceiling {cfg.worker.max_model}@{cfg.worker.max_reasoning}, "
                f"concurrency {cfg.worker.max_concurrent}"
            )
            return 0
        if args.config_cmd == "forge":
            from middle_manager.setup.wizard import config_forge

            cfg = config_forge(args.kind, args.twg_path)
            tool = "twg bb" if cfg.forge.kind == "bitbucket" else "gh"
            print(f"forge: {cfg.forge.kind} ({tool})")
            return 0
        if args.config_cmd == "authority":
            overrides: dict = {}
            quote = (args.quote or "").strip()
            if args.allow_merge and not quote:
                # Standing merge authority comes only from the user's own words, never
                # from the manager's judgment or a card answer, and it stays traceable.
                print(
                    "refused: turning merge authority on needs the user's own words that "
                    'you may merge, as `--quote "..."`; it is never your call or a card '
                    "answer",
                    file=sys.stderr,
                )
                return 2
            if args.allow_merge:
                # Turning it on: record first, so a database error never leaves merging
                # on with nothing saying who allowed it.
                print(f"recorded as decision #{_record_merge_authority(True, quote)}")
            if args.allow_merge is not None:
                overrides["merge"] = args.allow_merge
            cfg = config_authority(overrides)
            print(f"merge authority: {'on' if cfg.authority.merge else 'off'}")
            if args.allow_merge is False:
                # Turning it off: save first, so a database error never leaves merging
                # on; a failed record is said, not fatal.
                try:
                    print(f"recorded as decision #{_record_merge_authority(False, quote)}")
                except Exception as exc:  # noqa: BLE001 - merging is already off
                    print(
                        f"merging is off, but recording that decision failed ({exc}); "
                        "the handoff may still show the old grant until it is recorded "
                        "with `mm config authority --no-allow-merge`",
                        file=sys.stderr,
                    )
            return 0
        if args.config_cmd == "claude":
            from middle_manager.config import default_claude_allowed_tools, save_config

            cfg = load_config(validate=False)
            if args.reset:
                cfg.claude.allowed_tools = default_claude_allowed_tools()
            if args.allowed_tools is not None:
                cfg.claude.allowed_tools = [
                    part.strip() for part in args.allowed_tools.split(",") if part.strip()
                ]
            if args.permission_mode is not None:
                cfg.claude.permission_mode = args.permission_mode
            save_config(cfg)
            from middle_manager import health as _health

            print(_health.describe_claude_tools(_health.claude_tool_profile()))
            print(f"claude worker permission mode: {cfg.claude.permission_mode}")
            return 0
        if args.config_cmd == "health":
            from middle_manager.config import save_config

            cfg = load_config(validate=False)
            if args.quiet_minutes is not None:
                cfg.health.quiet_minutes = args.quiet_minutes
            if args.plan_minutes is not None:
                cfg.health.plan_minutes = args.plan_minutes
            if args.max_stale_stacks is not None:
                cfg.health.max_stale_stacks = args.max_stale_stacks
            if getattr(args, "min_free_gb", None) is not None:
                cfg.health.min_free_gb = args.min_free_gb
            if getattr(args, "turn_limit", None) is not None:
                cfg.health.turn_limit = args.turn_limit
            save_config(cfg)
            from middle_manager.config import describe_duration, parse_turn_limit

            limit = parse_turn_limit(cfg.health.turn_limit)
            print(
                f"worker health: flag a worker after {cfg.health.quiet_minutes}m of silence, "
                f"or {cfg.health.plan_minutes}m without a plan; refuse dispatch above "
                f"{cfg.health.max_stale_stacks} stale compose stack(s); a new worktree needs "
                f"{cfg.health.min_free_gb:g} GB free; stop a worker turn after "
                + (describe_duration(limit) if limit is not None else "no limit (none)")
            )
            return 0
        if args.config_cmd == "context":
            from middle_manager.config import save_config

            cfg = load_config(validate=False)
            for name in ("save_at", "pause_at", "window_tokens"):
                value = getattr(args, name, None)
                if value is not None:
                    setattr(cfg.context, name, value)
            save_config(cfg)
            window = cfg.context.window_tokens
            print(
                f"low context: hand off at {cfg.context.save_at}% left, pause at "
                f"{cfg.context.pause_at}%; transcript estimates use "
                + (f"a {window:,}-token window" if window else "the detected window")
            )
            return 0
        if args.config_cmd == "assessments":
            cfg = load_config(validate=False)
            policy = cfg.assessments
            for name in (
                "enabled",
                "completed_runs",
                "max_days",
                "cooldown_days",
                "minimum_runs",
                "failure_trigger_count",
                "max_actions",
            ):
                value = getattr(args, name, None)
                if value is not None:
                    setattr(policy, name, value)
            from middle_manager.config import save_config

            save_config(cfg)
            print(
                "assessment cadence: "
                f"{'on' if policy.enabled else 'off'}, every {policy.completed_runs} completed "
                f"runs or {policy.max_days} days, {policy.cooldown_days}-day cooldown"
            )
            return 0
    except ConfigError as exc:
        print(f"config failed: {exc}", file=sys.stderr)
        return 1
    print("no config subcommand given", file=sys.stderr)
    return 2


def _cmd_repo(args: argparse.Namespace) -> int:
    from middle_manager.repos import (
        RepoError,
        add_repo,
        describe_behind,
        describe_sparse,
        get_provision,
        get_settings,
        list_repos,
        set_provision,
        set_settings,
        set_sparse,
        sync_repo,
    )
    from middle_manager.repos import sparse_paths_of as repo_sparse_paths

    try:
        if args.repo_cmd == "set":
            from middle_manager.environment import REPO_COLUMNS

            if args.sparse is not None and args.no_sparse:
                raise RepoError("--sparse and --no-sparse contradict each other; pick one")
            changes = {col: getattr(args, col, None) for col in REPO_COLUMNS}
            asked = (
                args.migrations_glob is not None
                or args.no_ci is not None
                or args.forge_check_seconds is not None
                or args.forge_refs is not None
                or any(value is not None for value in changes.values())
            )
            settings = (
                set_settings(
                    args.name,
                    migrations_glob=args.migrations_glob,
                    no_ci=args.no_ci,
                    forge_check_seconds=args.forge_check_seconds,
                    forge_refs=args.forge_refs,
                    **changes,
                )
                if asked
                else get_settings(args.name)
            )
            if args.sparse is not None or args.no_sparse:
                settings = set_sparse(args.name, None if args.no_sparse else args.sparse)
            print(settings.describe())
            return 0
        if args.repo_cmd == "provision":
            asked = args.clear or args.command is not None or args.reuse_venv is not None
            settings = (
                set_provision(
                    args.name,
                    command=args.command,
                    reuse_venv=args.reuse_venv,
                    clear=args.clear,
                )
                if asked
                else get_provision(args.name)
            )
            print(settings.describe())
            return 0
        if args.repo_cmd == "add":
            from middle_manager.repos import is_forge_url

            if args.forge_url and not is_forge_url(args.forge_url):
                raise RepoError(
                    f"--forge-url must be a forge URL (https://github.com/<owner>/<repo>, or "
                    "https://bitbucket.org/<workspace>/<repo> once `mm config forge --forge "
                    f"bitbucket` is set), not {args.forge_url!r}"
                )
            added = add_repo(
                args.url,
                name=args.name,
                forge_url=args.forge_url,
                sparse=args.sparse,
                depth=args.depth,
            )
            short_sha = added.base_sha[:8] if added.base_sha else "?"
            print(
                f"registered {added.name} from {added.origin} "
                f"(branch {added.default_branch}, base {short_sha}, "
                f"forge {added.forge_url})"
            )
            for note in added.notes:
                print(f"  {note}")
            print(f"  {_rules_summary(added.name)}")
            return 0
        if args.repo_cmd == "list":
            repos = list_repos()
            if not repos:
                print("no repositories registered")
                return 0
            for r in repos:
                sha = (r.get("base_sha") or "?")[:8]
                forge = r.get("forge_url") or "NO FORGE — deliver cannot open PRs"
                sparse = repo_sparse_paths(r)
                print(
                    f"{r['name']:<24} {r['default_branch'] or '?':<12} {sha}  "
                    f"{r['origin']}  ->  {forge}"
                    + (f"  [{describe_sparse(sparse)}]" if sparse is not None else "")
                )
                print(f"    {_freshness(r)}; {_rules_summary(r['name'])}")
            return 0
        if args.repo_cmd == "sync":
            res = sync_repo(args.name, clean_stray_mm=args.clean_stray_mm)
            if res.fast_forwarded:
                previous = (res.previous_sha or "?")[:8]
                print(
                    f"synced {args.name}: fast-forwarded {res.default_branch} "
                    f"{previous} -> {res.base_sha[:8]}"
                )
            else:
                print(
                    f"synced {args.name}: {res.default_branch} already at "
                    f"{res.base_sha[:8]} (nothing to fast-forward)"
                )
            where = f"{res.remote}/{res.default_branch}"
            print(f"  before this sync: {describe_behind(res.behind, where=where)}")
            if res.rules_summary:
                print(f"  {res.rules_summary}")
            for note in res.notes:
                print(f"  {note}")
            return 0
        if args.repo_cmd == "rules":
            return _cmd_repo_rules(args)
    except RepoError as exc:
        print(f"repo error: {exc}", file=sys.stderr)
        return 1
    print("no repo subcommand given", file=sys.stderr)
    return 2


def _rules_summary(name: str) -> str:
    """The one-line rule-file summary for a registered repo, read from the database only."""
    from middle_manager import repo_rules
    from middle_manager.state import init_db, store

    conn = init_db()
    row = store.get_repo(conn, name)
    return repo_rules.summary_line(conn, row) if row is not None else "rules: unknown repo"


def _freshness(row: dict) -> str:
    """How far behind a base clone was at its last fetch. Never fetches."""
    from middle_manager.repos import describe_behind

    fetched = row.get("fetched_at")
    if not fetched:
        return f"base clone: freshness unknown until `mm repo sync {row['name']}`"
    when = fetched[:16].replace("T", " ") + " UTC"
    where = f"remote {row.get('default_branch') or 'default branch'}"
    behind = describe_behind(row.get("behind_count"), where=where)
    return f"base clone: {behind} at the last fetch ({when})"


def _cmd_repo_rules(args: argparse.Namespace) -> int:
    """`mm repo rules`: list a repo's rule files, or record reads and notes."""
    from middle_manager import repo_rules
    from middle_manager.repos import RepoError

    if args.read is not None and args.read_all:
        raise RepoError("--read and --read-all overlap; use one")
    recorded: list[str] = []
    if args.note is not None:
        recorded.append(repo_rules.set_note(args.name, args.note[0], args.note[1]))
    if args.read is not None or args.read_all:
        recorded.extend(repo_rules.mark_read(args.name, None if args.read_all else args.read))
    if args.note is not None or args.read is not None or args.read_all:
        if args.json:
            print(json.dumps({"repo": args.name, "recorded": recorded}, indent=2))
        else:
            print("\n".join(recorded))
        return 0
    report = repo_rules.check(args.name)
    print(json.dumps(report.as_dict(), indent=2) if args.json else repo_rules.render(report))
    return 0


def _app_line(server) -> str:
    if server.app_url:
        return f"Command Center at {server.app_url}"
    return f"Command Center not started: {server.app_error or 'unknown reason'}"


def _serve_and_say(server) -> None:
    """Run the serve loop, then say what its drain did, also when the loop failed.

    A loop that raises drains before it re-raises (``SupervisorServer._serve_loop``);
    the summary is printed here first, so a detached supervisor's log names the
    tasks it interrupted even when it is going down with an error.
    """
    try:
        server._serve_loop()
    except Exception as exc:
        if server.drained is not None:
            print(_drained(server.drained), flush=True)
        print(
            f"supervisor stopped: its serve loop failed ({type(exc).__name__}: {exc}), "
            "after stopping and recording every running turn",
            flush=True,
        )
        raise
    if server.drained is not None:
        print(_drained(server.drained), flush=True)
    print("supervisor stopped", flush=True)


def _cmd_supervisor(args: argparse.Namespace) -> int:
    from middle_manager import daemon
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable
    from middle_manager.supervisor.server import (
        SupervisorOwned,
        SupervisorServer,
        default_socket_path,
    )

    if args.supervisor_cmd == "start" or (
        args.supervisor_cmd == "serve" and getattr(args, "detach", False)
    ):
        # Detached: its own session, no harness-tracked parent to be reclaimed
        # under memory pressure (issue #80). The parent returns once the child
        # holds the owner lock and is listening.
        def body(ready) -> None:
            server = SupervisorServer(app=True)
            try:
                server._bind()
            except SupervisorOwned as exc:
                ready(f"refused: {exc}")
                return
            # SIGTERM (how a detached supervisor is usually ended) drains like
            # `mm supervisor stop`; what it did goes to the log.
            server.stop_on_signals()
            print(f"supervisor listening on {server.socket_path} (detached)", flush=True)
            print(_app_line(server), flush=True)
            ready("ok")
            _serve_and_say(server)

        try:
            pid, log = daemon.detach("supervisor", body)
        except daemon.DetachError as exc:
            print(f"refusing to start: {exc}", file=sys.stderr)
            return 1
        print(f"supervisor started detached (pid {pid}) at {default_socket_path()}; log {log}")
        return 0

    if args.supervisor_cmd == "serve":
        server = SupervisorServer(app=True)
        try:
            server._bind()
        except SupervisorOwned as exc:
            print(f"refusing to start: {exc}", file=sys.stderr)
            return 1
        # Ctrl-C and SIGTERM drain like `mm supervisor stop`: each running turn is
        # recorded, and a second press while that runs does not cut it short.
        server.stop_on_signals()
        print(f"supervisor listening on {server.socket_path} (Ctrl-C to stop)", flush=True)
        print(_app_line(server), flush=True)
        _serve_and_say(server)
        return 0

    from middle_manager.supervisor import version

    client = SupervisorClient()
    try:
        if args.supervisor_cmd == "status":
            resp = client.ping(timeout=version.PING_TIMEOUT_SECONDS)
            outdated = version.mismatch(resp)
            if outdated:
                print(outdated)
            found = daemon.recorded("supervisor")
            how = " (detached)" if found.pid is not None and found.pid == resp.get("pid") else ""
            code = resp.get("code_version")
            served = f"; code {code}, schema {resp.get('schema_version')}" if code else ""
            print(f"supervisor up (pid {resp.get('pid')}){how} at {default_socket_path()}{served}")
            if how:
                print(f"log: {daemon.log_path('supervisor')}")
            if found.note():
                print(found.note())
            return 0
        if args.supervisor_cmd == "stop":
            resp = client.shutdown()
            print(_drained(resp))
            return 0
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        # Nothing answers: a pid file left by a crash or a reboot is stale.
        note = daemon.recorded("supervisor").note()
        if note:
            print(note, file=sys.stderr)
        return 1
    except TimeoutError as exc:
        # It runs and holds its socket but did not answer: busy or hung, not gone.
        print(f"supervisor: did not answer ({exc or 'timed out'})", file=sys.stderr)
        return 1
    return 2


def _registered_repo_origin(repo: str) -> str | None:
    """The base clone's ``origin`` URL for a registered repo, or None if unknowable.

    This is the remote a worker's worktree inherits, so it is the one a warning
    about where a push would land has to name. A repo that is not registered (or
    a state tree that cannot be opened) simply yields no answer: the dispatch
    itself reports that, and a warning must never be the thing that fails.
    """
    try:
        from middle_manager import repos
        from middle_manager.state import init_db, store

        row = store.get_repo(init_db(), repo)
        if row is None:
            return None
        return repos.remote_url(row["local_path"])
    except Exception:
        return None


def _cmd_brief(args: argparse.Namespace) -> int:
    """`mm brief lint <file>`: what a worker cannot recover from in this brief."""
    from middle_manager import brief_lint, preflight

    try:
        text = preflight.read_brief(args.file)
    except preflight.PreflightError as exc:
        print(f"brief lint: {exc}", file=sys.stderr)
        return 1
    findings = brief_lint.lint_brief(text, ends_at=args.ends_at)
    if args.provider == "claude":
        from middle_manager.providers.claude import effective_allowed_tools

        allowed, _source = effective_allowed_tools()
        findings += brief_lint.allowlist_findings(text, allowed)
    if args.prior_attempt is not None:
        findings += brief_lint.prior_attempt_findings(text, args.prior_attempt)
    findings.sort(key=lambda f: f.line)
    kind = "defect brief" if brief_lint.is_defect_brief(text) else "brief"
    if not findings:
        print(f"{args.file}: {kind}, no findings")
        return 0
    print(brief_lint.render(findings, args.file))
    print(f"{args.file}: {kind}, {len(findings)} finding(s)")
    return 1


def _dispatch_trust(args: argparse.Namespace, instructions: str, provider: str):
    """Run the dispatch trust checks for a registered repo; unregistered is the supervisor's."""
    from middle_manager import preflight
    from middle_manager.state import init_db, store

    conn = init_db()
    repo_row = store.get_repo(conn, args.repo)
    if repo_row is None:
        return preflight.DispatchTrust()
    base, lease_source = args.base, None
    if args.stack_on is not None:
        parent = store.get_task(conn, args.stack_on)
        if parent is not None and parent["branch"]:
            base, lease_source = base or parent["branch"], parent["worktree_path"]
    allowed: list[str] = []
    if provider == "claude":
        from middle_manager.providers.claude import effective_allowed_tools

        allowed, _source = effective_allowed_tools()
    return preflight.trust_checks(
        repo_row,
        instructions,
        provider=provider,
        accepted=list(dict.fromkeys(args.accept_preflight)),
        base_branch=base,
        lease_source=lease_source,
        allowed=allowed,
    )


def _cmd_dispatch(args: argparse.Namespace) -> int:
    return run_dispatch(args)[0]


def run_dispatch(args: argparse.Namespace, *, out=None, err=None) -> tuple[int, dict | None]:
    """``mm dispatch`` with its output going to ``out``/``err``; returns (exit code, response).

    The plan's parts start through here too (see :mod:`middle_manager.plan_parts`), so a
    part gets exactly the checks, routing and stacking a hand-run dispatch gets.
    """
    from middle_manager import brief_lint, health, preflight
    from middle_manager.config import default_worker_provider
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    out = out or sys.stdout
    err = err or sys.stderr

    try:
        health.require_dispatch_capacity(args.repo)
    except health.DispatchHealthError as exc:
        print(f"dispatch refused: {exc}", file=err)
        return 1, None

    # Preflight first: refuse before any task state exists, and say why plainly.
    if args.accept_preflight and not (args.reason or "").strip():
        print(
            "dispatch: --accept-preflight needs --reason saying why the check is waved through",
            file=err,
        )
        return 2, None
    if args.brief and args.instructions:
        print("dispatch: pass --brief <file> or --instructions, not both", file=err)
        return 1, None
    if not args.title and not args.brief:
        print(
            "dispatch: name the objective with --title, or pass --brief <file> and let the "
            "brief's first Markdown heading name it",
            file=err,
        )
        return 1, None
    try:
        instructions = preflight.read_brief(args.brief) if args.brief else (args.instructions or "")
        preflight.check_disk()
    except preflight.PreflightError as exc:
        print(f"dispatch refused: {exc}", file=err)
        return 1, None
    # An omitted --provider means "whatever this instance runs workers as", never
    # the stub provider: defaulting to `fake` sent a real task to a fake worker on
    # 2026-09-04, which pushed a stub branch to a live GitHub remote (issue #49).
    provider = args.provider or default_worker_provider()
    if args.brief:
        findings = brief_lint.lint_brief(instructions, ends_at=args.ends_at)
        # The worker's actual command surface, and the history of the objective
        # (issue #79): friction a brief can avoid before the worker is out the door.
        if provider == "claude":
            from middle_manager.providers.claude import effective_allowed_tools

            allowed, _source = effective_allowed_tools()
            findings += brief_lint.allowlist_findings(instructions, allowed)
        prior_note = None
        with contextlib.suppress(Exception):
            from middle_manager import prior_attempts
            from middle_manager.state import init_db, store

            conn = init_db()
            repo_row = store.get_repo(conn, args.repo)
            guess = args.title or preflight.title_from_brief(instructions) or ""
            prior = prior_attempts.for_dispatch(
                conn,
                repo_row["id"] if repo_row is not None else None,
                guess,
                explicit=args.prior_attempt,
                brief_path=args.brief,
            )
            prior_note = prior.describe() if prior is not None else None
        findings += brief_lint.prior_attempt_findings(instructions, prior_note)
        findings.sort(key=lambda f: f.line)
        if findings:
            # Wrong premises and self-contradicting scope cost 25 and 13 reflections
            # in cycle 4 (issue #59); say so before the worker is out the door.
            print(f"brief lint: {len(findings)} finding(s) in {args.brief}", file=err)
            print(brief_lint.render(findings, args.brief), file=err)
            if args.strict:
                print(
                    "dispatch refused: --strict and the brief lint found problems; fix the "
                    "brief (see `mm brief lint`) or dispatch without --strict",
                    file=err,
                )
                return 1, None

    title = args.title
    if not title:
        title = preflight.title_from_brief(instructions)
        if not title:
            print(
                f"dispatch: {args.brief} has no Markdown heading to take the objective from — "
                "open the brief with a '# ...' heading, or pass --title",
                file=err,
            )
            return 1, None
        print(f'objective taken from the brief\'s first heading: "{title}"', file=out)

    if provider == "fake":
        from middle_manager import repos

        origin = _registered_repo_origin(args.repo)
        if origin and not repos.is_local_remote(origin):
            print(
                f"warning: --provider fake on {args.repo}, whose origin is {origin} — the fake "
                "worker writes a stub and refuses to push to a remote that is not a local path; "
                "pass --provider claude or --provider codex for real work",
                file=out,
            )

    # The remote, starting commit and gate a worker is about to be handed (issue
    # #95). The lease itself is checked by the supervisor once it exists.
    trust = preflight.DispatchTrust()
    try:
        trust = _dispatch_trust(args, instructions, provider)
    except preflight.PreflightError as exc:
        hint = f" (override: --accept-preflight {exc.check} --reason ...)" if exc.check else ""
        print(f"dispatch refused: {exc}{hint}", file=err)
        return 1, None
    for check, text in trust.overridden.items():
        if text:
            print(f"preflight {check} accepted ({args.reason}): {text}", file=out)

    client = SupervisorClient()
    try:
        resp = client.dispatch_task(
            repo=args.repo,
            title=title,
            instructions=instructions,
            provider=provider,
            model=args.model,
            reasoning=args.reasoning,
            run_id=args.run_id,
            base=args.base,
            stack_on=args.stack_on,
            prior_attempt=args.prior_attempt,
            brief_path=str(Path(args.brief).expanduser().resolve()) if args.brief else None,
            ends_at=args.ends_at,
            time_limit=args.time_limit,
            expect_base=trust.expect_base,
            starting_sha=trust.starting_sha,
            accepted_preflight=trust.accepted(),
            preflight_reason=args.reason,
        )
    except SupervisorUnavailable as exc:
        print(str(exc), file=err)
        return 1, None
    except TimeoutError:
        # The supervisor is still working (leasing a worktree on a large repository
        # can take minutes) and the task row may already exist with its brief
        # archived. Dispatching again would start the same objective twice.
        print(
            "dispatch: the supervisor did not answer in time; it may still be starting the "
            "task. Check `mm status` before dispatching again; a task that never got a "
            "worker resumes with its full brief (`mm resume <id>`).",
            file=err,
        )
        # Unknown, not refused: a plan part keeps its claim on this (plan_parts.py).
        return 1, {"ok": False, "unknown": True}
    except (OSError, json.JSONDecodeError) as exc:
        # The request went out and the connection broke before a whole answer came
        # (a truncated reply too): as unknown as a timeout, since the supervisor may
        # have made the task.
        print(
            f"dispatch: the connection to the supervisor broke before it answered ({exc}); "
            "it may still be starting the task. Check `mm status` before dispatching again.",
            file=err,
        )
        return 1, {"ok": False, "unknown": True}
    if not resp:
        print(
            "dispatch: the supervisor closed the connection without an answer; it may still "
            "be starting the task. Check `mm status` before dispatching again.",
            file=err,
        )
        return 1, {"ok": False, "unknown": True}
    if not resp.get("ok"):
        print(_launch_failed("dispatch", resp), file=err)
        return 1, None
    print(
        f"dispatched task {resp['task_id']} in run {resp['run_id']} (branch {resp['branch']})",
        file=out,
    )
    if resp.get("prior_attempt"):
        print(
            f"prior attempt: task {resp['prior_attempt']} carried this objective before; the "
            "worker's environment block says how it ended",
            file=out,
        )
    if resp.get("routing"):
        r = resp["routing"]
        print(f"routing: {r['tier']} ({r['model']}/{r['reasoning']}) — {r['rule']}", file=out)
    for advisory in ("migration_advisory", "overlap_advisory"):
        if resp.get(advisory):
            print(resp[advisory], file=out)
    if resp.get("sparse_advisory"):
        print(f"WARNING: {resp['sparse_advisory']}", file=out)
    if resp.get("compose_project"):
        port = f" on port {resp['db_port']}" if resp.get("db_port") else ""
        print(
            f"environment: compose project {resp['compose_project']}{port}; receipts go "
            f"under {resp.get('evidence_path')}",
            file=out,
        )
    elif resp.get("evidence_path"):
        print(f"environment: receipts go under {resp['evidence_path']}", file=out)
    if instructions.strip():
        # Archived whether the instructions came from a file or the command line:
        # this is the copy `mm deliver` quotes when it writes the pull request body,
        # and the only durable record of the packet a worker actually received.
        # The supervisor archives it before leasing, so a dispatch whose reply
        # times out still leaves it; a supervisor from before that does not.
        archived = resp.get("brief_archived") or preflight.archive_brief(
            args.repo, int(resp["task_id"]), instructions
        )
        print(f"brief archived at {archived}", file=out)
    return 0, resp


def _cmd_worktree(args: argparse.Namespace) -> int:
    from middle_manager.worktree.reclaim import (
        human_bytes,
        human_known,
        human_total,
        list_worktrees,
        prune,
    )

    if args.worktree_cmd == "list":
        entries = list_worktrees(args.repo)
        if args.json:
            print(json.dumps([vars(e) for e in entries], indent=2))
            return 0
        if not entries:
            print("no leased or orphaned worktrees")
            return 0
        print(f"{'SLOT':<14}{'TASK':<7}{'STATUS':<14}{'STATE':<10}{'SIZE':>10}  BRANCH")
        for e in entries:
            state = "gone" if not e.exists else ("dirty" if e.dirty else "clean")
            if e.exists and not e.dirty and e.unpushed_commits > 0:
                state = f"+{e.unpushed_commits} local"
            task = str(e.task_id) if e.task_id else "-"
            if e.orphaned:
                status = "orphaned" if e.managed else "unmanaged"
            else:
                status = e.task_status or "?"
            print(
                f"{e.slot:<14}{task:<7}{status:<14}{state:<10}"
                f"{human_bytes(e.size_bytes):>10}  {e.branch}"
            )
        total = human_total(e.size_bytes for e in entries)
        free = human_total(e.size_bytes for e in entries if e.reclaimable)
        foreign = [e for e in entries if e.orphaned and not e.managed]
        orphans = [e for e in entries if e.orphaned and e.managed]
        line = f"{len(entries)} slot(s), {total} on disk, {free} prunable"
        if orphans:
            line += (
                f" — {len(orphans)} of them orphaned "
                f"({human_total(e.size_bytes for e in orphans)}, no active lease owns them)"
            )
        print(line)
        if foreign:
            print(
                f"{len(foreign)} slot(s) in those pools belong to a checkout this instance "
                "does not manage — listed as unmanaged, never counted, never pruned"
            )
        return 0

    res = prune(args.repo, dry_run=args.dry_run)
    verb = "would remove" if res["dry_run"] else "removed"
    for r in res["removed"]:
        if r.get("kept_on_disk"):
            print(f"  released {r['path']} — not reclaimed: {r['kept_on_disk']}")
            continue
        print(f"  {verb} {r['path']} ({human_bytes(r['size_bytes'])}) — {r['reason']}")
    for r in res["skipped"]:
        print(f"  kept {r['path']} ({human_bytes(r['size_bytes'])}) — {r['reason']}")
    from middle_manager import compose

    for stack in res.get("compose") or []:
        line = compose.describe(stack)
        if line:
            print(f"  {line}")
    print(
        f"{verb} {len(res['removed'])} worktree(s), "
        f"{human_known(res['reclaimed_bytes'], res.get('reclaimed_unknown'))} reclaimed; "
        f"{len(res['skipped'])} kept ({human_known(res['held_bytes'], res.get('held_unknown'))})"
    )
    return 0


def _cmd_wait(args: argparse.Namespace) -> int:
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    client = SupervisorClient()
    try:
        resp = client.wait_actionable(args.run_id, timeout=args.timeout, after_seq=args.after_seq)
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not resp.get("ok", True):
        print(f"wait failed: {resp.get('error', 'refused')}", file=sys.stderr)
        return 1
    if resp.get("timed_out"):
        print(f"run {args.run_id}: no actionable state within {args.timeout}s")
        return 0
    print(json.dumps(resp, indent=2))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    """Non-blocking snapshot of a run: task states, actionable events, usage.

    Reads the supervisor's live state (workers run in the background daemon) and
    returns immediately — it never waits. Use this to track progress inside a turn
    instead of the blocking ``mm wait``.
    """
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    client = SupervisorClient()
    try:
        snap = client.run_status(args.run_id)
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not snap.get("ok", True) or "run" not in snap:
        print(f"run {args.run_id}: {snap.get('error', 'not found')}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(snap, indent=2))
        return 0
    run = snap["run"]
    print(f'run {run["id"]} "{run.get("title", "")}" — {run.get("status", "?")}')
    for t in snap.get("tasks", []):
        prov = t.get("provider") or "?"
        print(f'  task {t["id"]} "{t.get("title", "")}" [{prov}] {t.get("status", "?")}')
    actionable = snap.get("actionable", [])
    if actionable:
        marks = ", ".join(f"{e['kind']}(seq {e['seq']})" for e in actionable)
        print(f"actionable: {marks}")
        # An event that names a reason is worth more than its kind: a worker whose
        # turn ended mid-gate has to say so here, or it reads as finished work. Only
        # while it is still true: a stop that a later turn finished is history, and
        # saying it under a finished task read as if the task had stopped again.
        status = {int(t["id"]): t.get("status") for t in snap.get("tasks", [])}
        stops: dict[int, tuple[int, str]] = {}
        for event in actionable:
            payload = event.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = {}
            if not isinstance(payload, dict) or payload.get("task_id") is None:
                continue
            task_id = int(payload["task_id"])
            if event["kind"] in ("worker_done", "worker_stopped", "blocked", "question"):
                stops.pop(task_id, None)  # a newer turn ending replaces an older stop
            if event["kind"] == "worker_stopped" and payload.get("summary"):
                stops[task_id] = (int(event["seq"]), str(payload["summary"]))
        for task_id, (_seq, summary) in sorted(stops.items(), key=lambda kv: kv[1][0]):
            if status.get(task_id) == "worker_stopped":
                print(f"  task {task_id}: {summary}")
    else:
        print("actionable: none")
    usage = snap.get("usage") or {}
    if usage:
        print(f"usage: in={usage.get('input_tokens', 0)} out={usage.get('output_tokens', 0)}")
    return 0


def _cmd_task(args: argparse.Namespace) -> int:
    """Snapshot a task, or run one of the lifecycle bookkeeping commands."""
    from middle_manager import compose
    from middle_manager.lifecycle import LifecycleError, close_task, set_task_status

    try:
        if args.task_cmd == "env":
            return _cmd_task_env(args)
        if args.task_cmd == "close":
            res = close_task(args.task_id, args.reason, not_the_worker=args.not_the_worker)
            lease = res.get("lease") or {}
            worker = res.get("worker") or {}
            if worker.get("was_running"):
                how = "killed it" if worker.get("killed") else "it stopped"
                print(f"task {args.task_id}: its worker was running; interrupted it and {how}")
            print(
                f"task {args.task_id}: {res['previous_status']} -> closed "
                f"({res['reason']}); {lease.get('note', 'no lease on record')}"
            )
            line = compose.describe(res.get("compose"))
            if line:
                print(line)
            return 0
        if args.task_cmd == "push":
            return _cmd_task_push(args)
        if args.task_cmd == "seen-push":
            return _cmd_task_seen_push(args)
        if args.task_cmd == "set-status":
            res = set_task_status(args.task_id, args.status, args.note)
            note = f" — {args.note}" if args.note else ""
            print(f"task {args.task_id}: {res['from']} -> {res['to']}{note}")
            return 0
    except LifecycleError as exc:
        print(f"task {args.task_cmd}: {exc}", file=sys.stderr)
        return 1
    return _cmd_task_show(args)


def _cmd_task_seen_push(args: argparse.Namespace) -> int:
    """Record that a person has seen what moved a task's branch outside mm.

    `mm status` and `mm health` name such a move (and a worker's changed git
    configuration) until this is run; nothing else changes (a rotation to-do
    stays open until it is done).
    """
    from middle_manager import worker_push
    from middle_manager.state import init_db, store

    conn = init_db()
    if store.get_task(conn, args.task_id) is None:
        print(f"task {args.task_id} not found", file=sys.stderr)
        return 1
    count = worker_push.mark_seen(conn, args.task_id)
    if not count:
        print(f"task {args.task_id}: nothing that moved its branch outside mm is waiting")
        return 0
    print(
        f"task {args.task_id}: {count} report(s) marked seen; `mm status` and `mm health` "
        "stop naming them"
    )
    return 0


def _cmd_task_push(args: argparse.Namespace) -> int:
    """Push a task's lease branch by hand: the manual form of the harness's rescue.

    The supervisor does this itself when a worker files a done note it could not
    push. This is the same push for every other case — a task whose rescue was
    refused and whose hook has since been fixed, or a worktree the manager wants
    on the remote before reviewing it.
    """
    from middle_manager import turn_end
    from middle_manager.state import init_db

    result = turn_end.push_lease_branch(init_db(), args.task_id)
    if not result.pushed:
        print(f"task {args.task_id}: {result.note}", file=sys.stderr)
        return 1
    print(f"task {args.task_id}: {result.note}")
    return 0


def _cmd_task_env(args: argparse.Namespace) -> int:
    """Small facts attached to a task — today, the compose stack it owns."""
    from middle_manager import compose
    from middle_manager.state import init_db, store

    conn = init_db()
    if store.get_task(conn, args.task_id) is None:
        print(f"task {args.task_id} not found", file=sys.stderr)
        return 1
    if args.task_env_cmd == "set":
        for assignment in args.assignments:
            key, sep, value = assignment.partition("=")
            if not sep or not key.strip():
                print(f"expected key=value, got {assignment!r}", file=sys.stderr)
                return 1
            key, value = key.strip(), value.strip()
            if key == compose.COMPOSE_PROJECT_KEY:
                try:
                    compose.record_project(args.task_id, value, conn=conn)
                except compose.ComposeError as exc:
                    print(f"task env set: {exc}", file=sys.stderr)
                    return 1
            else:
                store.set_task_env(conn, args.task_id, key, value)
            print(f"task {args.task_id}: {key} = {value}")
        return 0

    rows = store.task_env(conn, args.task_id)
    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2))
        return 0
    if not rows:
        print(f"task {args.task_id}: nothing recorded")
        return 0
    for row in rows:
        print(f"{row['key']} = {row['value']}  ({row['source']}, {row['updated_at']})")
    return 0


def _cmd_task_show(args: argparse.Namespace) -> int:
    """Non-blocking snapshot of a single task. Returns immediately; never waits."""
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    client = SupervisorClient()
    try:
        resp = client.task_status(args.task_id)
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    task = resp.get("task")
    if not task:
        print(f"task {args.task_id}: {resp.get('error', 'not found')}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(task, indent=2))
        return 0
    prov = task.get("provider") or "?"
    model = task.get("model")
    label = f"{prov}/{model}" if model else prov
    line = f'task {task["id"]} "{task.get("title", "")}" [{label}] {task.get("status", "?")}'
    if task.get("branch"):
        line += f"  branch {task['branch']}"
    print(line)
    from middle_manager import progress, turn_end
    from middle_manager.state import init_db

    conn = init_db()
    blocked = turn_end.pending_question(conn, args.task_id)
    if task.get("status") == turn_end.WORKER_STOPPED:
        verdict = turn_end.latest_stop_verdict(conn, args.task_id)
        if verdict is not None:
            print(f"stopped: {verdict.summary}")
        uncommitted = turn_end.uncommitted_count(conn, task)
        if uncommitted:
            print(turn_end.uncommitted_line(uncommitted))
        if verdict is not None:
            if blocked is None and verdict.phase == "plan":
                print(
                    f"it waits on its plan review: `mm review plan {args.task_id} ...`, then "
                    "`mm resume` sends it the review"
                )
            elif blocked is None:
                print(
                    "resume with `mm resume` (no --message needed) to send it back with that reason"
                )
    if blocked is not None:
        print(f"Blocked: {blocked}")
        print(f'answer with `mm answer {args.task_id} --answer "..."`')
    print(f"progress: {progress.describe(progress.latest(args.task_id))}")
    return 0


def _cmd_stack(args: argparse.Namespace) -> int:
    """Render, merge, or rebuild a native pull-request stack."""
    from middle_manager import compose
    from middle_manager.stack_merge import merge_stack
    from middle_manager.stacks import StackError, rebuild_layer, render_stack, stack_layers

    try:
        if args.command_or_id == "merge":
            if args.id is None:
                raise StackError("merge needs a task id")
            result = merge_stack(args.id, all_layers=args.all, layer_by_layer=args.layer_by_layer)
            for line in result.notes:
                print(line)
            for repaired in result.repaired:
                print(
                    f"task {repaired['task_id']}: PR #{repaired['pr']} updated onto the layer "
                    "below it; CI re-running"
                )
            for merged in result.merged:
                print(
                    f"task {merged['task_id']}: PR #{merged['pr']} merged at "
                    f"{merged['merge_commit'][:8]} and recorded"
                )
                torn_down = compose.describe(merged.get("compose"))
                if torn_down:
                    print(torn_down)
            for changed in result.retargeted:
                unstacked = (
                    " (unstacked from its GitHub stack first)" if changed.get("unstacked") else ""
                )
                print(
                    f"task {changed['task_id']}: PR #{changed['pr']} retargeted to "
                    f"{changed['base']}{unstacked}"
                )
            if result.stopped:
                print(f"stack merge stopped: {result.stopped}", file=sys.stderr)
                return 1
            return 0
        if args.command_or_id == "rebuild":
            if args.id is None:
                raise StackError("rebuild needs a task id")
            rebuilt = rebuild_layer(args.id)
            print(f"task {args.id}: {rebuilt['note']}")
            return 0
        if args.id is not None:
            raise StackError("view takes one task or run id")
        try:
            identifier = int(args.command_or_id)
        except ValueError as exc:
            raise StackError("expected a task/run id, `merge <task>`, or `rebuild <task>`") from exc
        layers = stack_layers(identifier)
    except StackError as exc:
        print(f"stack: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([vars(layer) for layer in layers], indent=2))
        return 0
    print(render_stack(layers))
    return 0


def _cmd_lease(args: argparse.Namespace) -> int:
    from middle_manager.lifecycle import LifecycleError, release_task_lease

    try:
        res = release_task_lease(args.task_id, reason=args.reason, remove_branch=args.remove_branch)
    except LifecycleError as exc:
        print(f"lease release: {exc}", file=sys.stderr)
        return 1
    print(f"task {args.task_id}: {res['note']}")
    return 0


_FORCE_UNREVIEWED_HELP = (
    "go past a plan note that has no `mm review plan` yet; the reason is recorded as an event"
)


def _launch_failed(verb: str, resp: dict) -> str:
    """A supervisor refusal as the CLI says it, with what only a person asking needs.

    The disk gate in the supervisor leaves out how much `mm worktree prune` would
    reclaim: measuring it walks every worktree, too dear for a retry loop.
    """
    line = f"{verb} failed: {resp.get('error')}"
    if resp.get("code") == "disk":
        from middle_manager import preflight

        line += f" {preflight.reclaim_hint()}"
    return line


def _floor_gb(raw: str) -> float:
    """``--min-free-gb``: a finite number of GB, zero or more."""
    from middle_manager import preflight

    try:
        value = preflight.parse_floor(raw, where="--min-free-gb")
    except preflight.FloorError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if value is None:
        raise argparse.ArgumentTypeError("--min-free-gb needs a number of GB")
    return value


_NOT_THE_WORKER_HELP = (
    "a live pid on the task's runner row that could not be proven to be its worker, which "
    "you have checked (ps -p PID) and is not; its row is closed, nothing is signalled, and "
    "this is recorded"
)


def _turn_limit_arg(value: str) -> str:
    """A `--time-limit` / `--turn-limit` value, checked here and kept as written."""
    from middle_manager.config import ConfigError, parse_turn_limit

    try:
        parse_turn_limit(value)
    except ConfigError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value.strip()


def _drained(resp: dict) -> str:
    """What a supervisor stop did to the workers it found running."""

    def tasks(ids) -> str:
        return ", ".join(f"task {i}" for i in ids) or "none"

    if "interrupted" not in resp:
        return "supervisor shutdown requested"
    if resp["interrupted"]:
        line = (
            f"supervisor stopped; interrupted: {tasks(resp['interrupted'])} (each recorded "
            "worker_stopped, for `mm resume`)"
        )
    else:
        line = "supervisor stopped; no worker was running"
    line += f"; killed after ignoring the interrupt: {tasks(resp.get('killed') or [])}"
    for held in resp.get("held_open") or []:
        holders = ", ".join(str(pid) for pid in held.get("holders") or []) or "not found"
        line += (
            f"; task {held['task_id']}'s output was still held by a process outside its "
            f"worker's process group (pid {holders}), which the stop did not end: "
            "the turn was recorded without it"
        )
    if resp.get("launching"):
        line += (
            f"; still preparing a launch when the drain ran out, so no worker started: "
            f"{tasks(resp['launching'])} (each recorded worker_stopped; "
            + ", ".join(f"`mm resume {i}`" for i in resp["launching"])
            + " once the supervisor is running)"
        )
    if resp.get("unfinished"):
        line += (
            f"; still recording its turn when the supervisor exited: "
            f"{tasks(resp['unfinished'])} (run `mm reconcile` after the next start)"
        )
    stopped = resp.get("stopped_commands") or []
    if stopped:
        line += (
            f"; stopped {len(stopped)} command(s) it had started that were still running "
            "(a stopped push is recorded as not pushed, for `mm resume`): "
            + "; ".join(
                f"`{c.get('command')}`" + (f" in {c['cwd']}" if c.get("cwd") else "")
                for c in stopped
            )
        )
    return line


def _cmd_resume(args: argparse.Namespace) -> int:
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    client = SupervisorClient()
    try:
        resp = client.resume_task(
            args.task_id,
            message=args.message,
            ends_at=args.ends_at,
            force_unreviewed=args.force_unreviewed,
            not_the_worker=args.not_the_worker,
        )
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not resp.get("ok"):
        print(_launch_failed("resume", resp), file=sys.stderr)
        return 1
    print(
        f"resuming task {args.task_id} (session {resp.get('resumed_session')}) — "
        f"status {resp.get('status', 'in_progress')} (ends at {resp.get('ends_at', args.ends_at)})"
    )
    if resp.get("worktree_rebuilt"):
        print(f"worktree rebuilt: {resp['worktree_rebuilt'].get('summary')}")
    if args.verify_seconds <= 0:
        return 0
    # Saying in_progress is not the same as a worker running (issue #80): wait
    # for the process, and call its absence what it is.
    from middle_manager import liveness

    seen = liveness.verify(args.task_id, timeout=args.verify_seconds)
    print(seen.describe(args.task_id), file=sys.stderr if seen.verdict == "missing" else sys.stdout)
    return 1 if seen.verdict == "missing" else 0


def _cmd_steer(args: argparse.Namespace) -> int:
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    if args.interrupt and not (args.reason or "").strip():
        print('steer refused: --interrupt needs --reason "..."', file=sys.stderr)
        return 2
    client = SupervisorClient()
    try:
        resp = client.steer_task(
            args.task_id,
            args.message,
            delivery="replace" if args.replace else "append",
            force_unreviewed=args.force_unreviewed,
            interrupt_reason=args.reason if args.interrupt else None,
            not_the_worker=args.not_the_worker,
        )
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not resp.get("ok"):
        print(
            f"{_launch_failed('steer', resp)}\nYour message was not queued; send it again "
            "once that is fixed.",
            file=sys.stderr,
        )
        return 1
    status = resp.get("status")
    line = f"steer task {args.task_id}: mode={resp.get('mode')}"
    if status:
        line += f" status={status}"
    print(f"{line} {resp.get('note', '')}".rstrip())
    for item in resp.get("queue") or []:
        print(
            f"  steer event {item['event']} ({item['delivery']}, will be {item['will_be']}): "
            f"{item['preview']}"
        )
    return 0


def _cmd_answer(args: argparse.Namespace) -> int:
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    client = SupervisorClient()
    try:
        resp = client.answer_question(
            args.task_id,
            args.answer,
            scope=args.scope,
            rationale=args.rationale,
            not_the_worker=args.not_the_worker,
        )
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not resp.get("ok"):
        print(_launch_failed("answer", resp), file=sys.stderr)
        return 1
    if resp.get("decision_id") is None:
        print(f"resuming task {args.task_id}; no decision stored (the note had no text)")
    else:
        print(
            f"recorded decision {resp.get('decision_id')} ({args.scope}); "
            f"resuming task {args.task_id}"
        )
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    from middle_manager.review import (
        ReviewError,
        approval_note,
        build_bundle,
        is_approved_at_head,
        record_review,
    )

    if args.review_cmd == "plan":
        from middle_manager import plan_review_cli

        return plan_review_cli.run(args)
    try:
        if args.review_cmd == "show":
            from middle_manager import captures, plan_review_cli, progress
            from middle_manager.state import init_db, store

            bundle = build_bundle(args.task_id)
            # The worker's own report comes first, in full: judging a diff without
            # the evidence the worker filed is how a complete report was once read
            # as "missing".
            reports = progress.history(args.task_id)
            latest = progress.latest(args.task_id)
            if latest is not None:
                print(
                    f"worker report ({latest['phase']}, {len(reports)} report(s); "
                    f"full log: mm progress {args.task_id} --history):"
                )
                print(latest["note"] or "(no note)")
                print()
            # The receipts the worker named, listed so nobody approves a visual
            # change on the strength of a sentence about screenshots.
            conn = init_db()
            task = store.get_task(conn, args.task_id)
            paths = captures.capture_paths(r["note"] for r in reports)
            if task is not None:
                from middle_manager import health

                for advisory in health.usage_advisories(conn, task_id=args.task_id):
                    print(health.describe_usage_advisory(advisory))
                    print()
                # The evidence directory the environment block pinned is listed
                # whether or not the worker's report named it: a receipt filed
                # where the block said is never invisible to the reviewer.
                from middle_manager import environment

                repo_row = conn.execute(
                    "SELECT * FROM repos WHERE id = ?", (task["repo_id"],)
                ).fetchone()
                evidence_path = environment.evidence_path_for(
                    conn, args.task_id, repo_row, task["worktree_path"]
                )
                if evidence_path and os.path.isdir(evidence_path) and evidence_path not in paths:
                    paths.insert(0, evidence_path)
            listing = captures.render(
                paths, root=task["worktree_path"] if task is not None else None
            )
            if listing:
                print(listing)
                print()
            note = approval_note(args.task_id)
            if note:
                print(f"note on the standing approval: {note}")
                print()
            from middle_manager import final_report

            print(final_report.show_block(conn, args.task_id, bundle.head_sha))
            print()
            plan_record = plan_review_cli.show_block(args.task_id)
            if plan_record:
                print(plan_record)
                print()
            # Two unmerged tasks adding a migration off one revision is a red
            # migration graph after the second merge, and it is invisible in a
            # diff read on its own.
            if task is not None:
                from middle_manager import migrations

                flag = migrations.review_flag(init_db(), task)
                if flag:
                    print(flag)
                    print()
                # Where this layer sits in its stack and what has to merge before
                # it — the line ten reflections said the brief should have carried.
                from middle_manager import stacks

                order = stacks.merge_order(init_db(), task)
                if order:
                    print(order)
                    print()
            print(
                f"task {bundle.task_id}: {bundle.base_sha[:8]}..{bundle.head_sha[:8]} "
                f"({bundle.files_changed} file(s))"
            )
            print(
                f"head: {bundle.head_sha} (approve exactly this commit: `mm review approve "
                f"{bundle.task_id} --head {bundle.head_sha}`)"
            )
            print(bundle.diffstat or "(no changes)")
            return 0
        if args.review_cmd == "approve":
            from middle_manager import final_report
            from middle_manager.review import head_sha
            from middle_manager.state import init_db, store

            conn = init_db()
            task = store.get_task(conn, args.task_id)
            gone = _worktree_gone(task)
            if gone:
                print(f"review error: {gone}", file=sys.stderr)
                return 1
            head = head_sha(task["worktree_path"]) if task is not None else ""
            expected = (args.head or "").strip().lower()
            if args.head is not None and not re.fullmatch(r"[0-9a-f]{40}", expected):
                print(
                    f"review error: --head wants the full 40-character commit `mm review "
                    f"show {args.task_id}` printed; {args.head!r} is not one",
                    file=sys.stderr,
                )
                return 1
            if expected and expected != head.lower():
                # The approval names the commit `mm review show` displays, which is the
                # worktree's HEAD. Nothing else counts: not the forge's head, not a commit
                # fetched but not checked out.
                print(
                    f"review error: task {args.task_id}'s head moved: you named "
                    f"{expected[:12]}, but the worktree is at {head[:12] or 'unknown'}. "
                    f"Review the worktree's head (`mm review show {args.task_id}`) and "
                    "approve that one.",
                    file=sys.stderr,
                )
                return 1
            outside = _base_outside_below(conn, task)
            if outside:
                print(f"review error: {outside}", file=sys.stderr)
                return 1
            try:
                # Check every override (and that there is a report to override) before
                # the approval is written, so a typo cannot leave half a review behind.
                for spec in args.risk:
                    final_report.parse_override(spec)
                if args.risk:
                    final_report.require_report_at(conn, args.task_id, head)
            except final_report.ReportError as exc:
                print(f"review error: {exc}", file=sys.stderr)
                return 1
            res = record_review(
                args.task_id,
                "approved",
                args.findings or "",
                head=head if expected else None,
                note=args.note or "",
                pinned=bool(expected),
            )
            print(f"approved task {args.task_id} at {res['head_sha'][:8]}")
            from middle_manager import turn_end

            dirty = turn_end.uncommitted_count(conn, task)
            if dirty:
                # True of the commit, and safe: uncommitted files cannot ship without a
                # new commit, which needs a new review. Said so nobody thinks they were seen.
                print(
                    f"note: the worktree has {dirty} file(s) with uncommitted changes that "
                    "this approval does not cover"
                )
            elsewhere = _forge_elsewhere(conn, task, res["head_sha"])
            if elsewhere:
                print(elsewhere)
            if not expected:
                print(
                    f"warning: approved without --head: bound to {res['head_sha'][:8]}, the "
                    "head right now; pass the head `mm review show` printed so a commit "
                    "that lands in between is never approved unseen",
                    file=sys.stderr,
                )
            if res["note"]:
                print(f"note recorded with the approval: {res['note']}")
            if args.risk:
                review_row = conn.execute(
                    "SELECT id FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                    (args.task_id,),
                ).fetchone()
                for change in final_report.record_overrides(
                    conn, args.task_id, res["head_sha"], args.risk, review_id=review_row["id"]
                ):
                    print(
                        f"risk adjusted: {change['axis']} {change['from'] or '-'} -> "
                        f"{change['to']} ({change['reason']})"
                    )
            print(final_report.show_block(conn, args.task_id, res["head_sha"]))
            return 0
        if args.review_cmd == "request-changes":
            res = record_review(args.task_id, "changes_requested", args.findings or "")
            print(f"requested changes on task {args.task_id} at {res['head_sha'][:8]}")
            return 0
        if args.review_cmd == "status":
            approved, reason = is_approved_at_head(args.task_id)
            print(f"task {args.task_id}: {'APPROVED' if approved else 'NOT approved'} — {reason}")
            note = approval_note(args.task_id)
            if note:
                print(f"note on that approval: {note}")
            return 0 if approved else 1
    except ReviewError as exc:
        print(f"review error: {exc}", file=sys.stderr)
        return 1
    print("no review subcommand given", file=sys.stderr)
    return 2


def _cmd_deliver(args: argparse.Namespace) -> int:
    from middle_manager import compose
    from middle_manager.delivery import (
        DeliveryError,
        PullRequestNotOpened,
        deliver,
        record_merged,
    )

    try:
        if args.merged:
            res = record_merged(args.task_id, args.merged, refuse_live_worker=True)
            print(f"task {res.task_id}: {res.note}")
            line = compose.describe(res.compose)
            if line:
                print(line)
            return 0
        res = deliver(
            args.task_id,
            push=not args.no_push,
            open_pr=not args.no_pr,
            remote=args.remote,
            base=args.base,
            title=args.title,
            body_file=args.body_file,
            allow_files=args.allow_file,
            allow_reason=args.reason,
            allow_history=args.allow_history,
        )
    except PullRequestNotOpened as exc:
        print(f"delivery incomplete: {exc}", file=sys.stderr)
        return 1
    except DeliveryError as exc:
        print(f"delivery refused: {exc}", file=sys.stderr)
        return 1
    print(f"task {res.task_id}: {res.note}")
    if res.pr_url:
        print(f"PR: {res.pr_url}")
    return 0


def _cmd_artifact(args: argparse.Namespace) -> int:
    import json as _json

    from middle_manager.artifacts import ArtifactError, create_artifact

    try:
        sections = _json.loads(args.sections) if args.sections else []
        art = create_artifact(args.run_id, args.title, sections)
    except (ArtifactError, ValueError) as exc:
        print(f"artifact error: {exc}", file=sys.stderr)
        return 1
    print(f"artifact {art.id} written to {art.path}")
    print(f"feedback sidecar: {art.feedback_path}")
    return 0


def _cmd_feedback(args: argparse.Namespace) -> int:
    from middle_manager.artifacts import ArtifactError, read_feedback

    try:
        result = read_feedback(args.artifact_id)
    except ArtifactError as exc:
        print(f"feedback error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


def _cmd_memory(args: argparse.Namespace) -> int:
    from middle_manager import memory
    from middle_manager.repos import list_repos

    if args.memory_cmd == "init":
        memory.ensure_memory_layout()
        seeded = [
            memory.seed_repo_memory(
                r["name"], origin=r.get("origin"), default_branch=r.get("default_branch")
            )
            for r in list_repos()
        ]
        print(f"memory ready at {memory.memory_dir()} ({len(seeded)} repo(s) seeded)")
        return 0
    if args.memory_cmd == "path":
        print(memory.repo_dir(args.repo) if args.repo else memory.memory_dir())
        return 0
    if args.memory_cmd == "show":
        memory.ensure_memory_layout()
        if args.repo:
            notes, tasks = memory.repo_notes_path(args.repo), memory.repo_tasks_path(args.repo)
            if not notes.exists():
                print(f"no memory for repo {args.repo!r} yet", file=sys.stderr)
                return 1
            from middle_manager import progress

            print("# ---- progress (from `mm progress`) ----")
            print(progress.render_repo_log(args.repo))
            for path in (notes, tasks):
                if path.exists():
                    print(f"# ---- {path} ----")
                    print(path.read_text())
            return 0
        for path in (
            memory.board_path(),
            memory.preferences_path(),
            memory.relationships_path(),
            memory.improvements_path(),
        ):
            if path.exists():  # older installations only have the rule files
                print(f"# ---- {path} ----")
                print(path.read_text())
        print(
            "# Learnings and notes load from the state database: `mm learn list`, `mm note list`."
        )
        return 0
    if args.memory_cmd == "archive":
        from middle_manager import memory_items
        from middle_manager.state import init_db

        items = memory_items.archive(init_db(), search=args.search, limit=args.limit)
        if args.json:
            print(json.dumps(items, indent=2))
            return 0
        if not items:
            print("the archive is empty" if not args.search else "nothing in the archive matches")
            return 0
        for item in items:
            when = (item["retired_at"] or item["updated_at"] or "")[:10]
            why = f" ({item['retired_reason']})" if item["retired_reason"] else ""
            extra = f" [snapshot of {len(item['body'])} chars, see --json]" if item["body"] else ""
            print(
                f"#{item['id']} {item['kind']} {item['status']} {when}{why}: {item['text']}{extra}"
            )
        return 0
    print("no memory subcommand given", file=sys.stderr)
    return 2


def _note_line(item: dict) -> str:
    expires = (item["expires_at"] or "")[:10]
    scope = f"{item['scope']}, " if item["scope"] != "installation" else ""
    state = "" if item["status"] == "active" else f" [{item['status']}: {item['retired_reason']}]"
    return (
        f"#{item['id']} {item['text']} ({scope}until {item['retire_when']}, "
        f"expires {expires}){state}"
    )


def _learning_line(item: dict) -> str:
    when = (item["created_at"] or "")[:10]
    head = f"#{item['id']} [{item['scope']}] {item['text']}"
    origin = f"{item['source']} {when}"
    if item.get("quote"):
        origin += f', "{item["quote"]}"'
    if item.get("evidence"):
        origin += ", evidence: " + "; ".join(item["evidence"])
    state = "" if item["status"] == "active" else f" [{item['status']}: {item['retired_reason']}]"
    replaces = f" (replaces #{item['supersedes_id']})" if item.get("supersedes_id") else ""
    return f"{head}{replaces}\n    why: {item['why']} ({origin}){state}"


def _cmd_learn(args: argparse.Namespace) -> int:
    """Learnings: lasting rules, scoped to the installation, a repository or a workflow."""
    from middle_manager import memory_items
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.learn_cmd == "add":
            learning_id = memory_items.add_learning(
                conn,
                args.text,
                scope=args.scope,
                source=args.source,
                why=args.why,
                quote=args.quote,
                evidence=args.evidence,
                replaces=args.replaces,
            )
            replaced = f"; #{args.replaces} superseded" if args.replaces else ""
            print(f"learning #{learning_id} added ({args.scope}){replaced}")
            return 0
        if args.learn_cmd == "list":
            scope = memory_items.normalize_scope(conn, args.scope) if args.scope else None
            items = memory_items.list_items(conn, "learning", include_all=args.all, scope=scope)
            if args.json:
                print(json.dumps(items, indent=2))
                return 0
            if not items:
                print("no active learnings" if not args.all else "no learnings")
            for item in items:
                print(_learning_line(item))
            if scope and scope.startswith("workflow:"):
                print("(workflow learnings do not load automatically yet)")
            return 0
        if args.learn_cmd == "retire":
            memory_items.retire_learning(conn, args.id, reason=args.reason)
            print(f"learning #{args.id} retired (`mm memory archive` still has it)")
            return 0
        if args.learn_cmd == "promote":
            memory_items.promote_learning(conn, args.id, ref=args.ref)
            print(f"learning #{args.id} promoted to {args.ref}; it no longer loads here")
            return 0
    except memory_items.MemoryItemError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("no learn subcommand given", file=sys.stderr)
    return 2


def _cmd_note(args: argparse.Namespace) -> int:
    """Notes for the work under way; each retires itself when its condition is met."""
    from middle_manager import memory_items
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.note_cmd == "add":
            note_id = memory_items.add_note(conn, args.text, until=args.until, scope=args.scope)
            item = memory_items.item_dict(memory_items.get(conn, note_id))
            print(f"note #{note_id} added: {_note_line(item)}")
            return 0
        if args.note_cmd == "list":
            items = memory_items.list_items(conn, "note", include_all=args.all)
            if args.json:
                print(json.dumps(items, indent=2))
                return 0
            if not items:
                print("no active notes" if not args.all else "no notes")
                return 0
            for item in items:
                print(_note_line(item))
            return 0
        if args.note_cmd == "retire":
            memory_items.retire_note(conn, args.id, reason=args.reason)
            print(f"note #{args.id} retired (`mm memory archive` still has it)")
            return 0
        if args.note_cmd == "renew":
            item = memory_items.renew_note(conn, args.id, until=args.until)
            print(f"note #{args.id} renewed: {_note_line(item)}")
            return 0
    except memory_items.MemoryItemError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("no note subcommand given", file=sys.stderr)
    return 2


def _cmd_hook(args: argparse.Namespace) -> int:
    from middle_manager.hooks import hook_stdout

    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    print(hook_stdout(args.event, raw))
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    """Write the snapshot to `.mm/memory/handoff.md` and print the short pickup prompt."""
    from middle_manager import context_window
    from middle_manager.handoff import build_handoff

    if args.session and context_window.session_dir(args.session) is None:
        print(f"handoff: {args.session!r} is not a session id", file=sys.stderr)
        return 2
    if args.session and context_window.development():
        print(
            "handoff: this is a development session (MM_DEV); `mm handoff` writes the "
            "installation's manager state. Write your own pickup at "
            f"{context_window.pickup_path(args.session)} instead",
            file=sys.stderr,
        )
        return 2
    result = build_handoff()
    if args.session:
        snapshot = Path(result["snapshot"]).read_text(encoding="utf-8")
        result["pickup"] = str(
            context_window.write_pickup(args.session, snapshot, result["prompt"])
        )
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    if result.get("pickup"):
        print(f"pickup file for session {args.session}: {result['pickup']}", file=sys.stderr)
    for warning in result["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    print(result["prompt"])
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    from middle_manager import context_window

    if args.context_cmd in ("record", "statusline"):
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        with contextlib.suppress(Exception):  # a status line must never fail
            context_window.record_status_line(payload)
        if args.context_cmd == "statusline":
            print(context_window.status_text(payload))
        return 0
    sid = args.session or context_window.latest_session()
    if not sid or context_window.session_dir(sid) is None:
        print(
            "context: no session recorded yet (the status line records one after each reply); "
            "pass --session <id>",
            file=sys.stderr,
        )
        return 1
    if args.context_cmd == "pause":
        when = context_window.mark_paused(sid).read_text().strip()
        print(f"pause marker set for session {sid} at {when}")
        return 0
    if args.context_cmd == "unpause":
        cleared = context_window.clear_paused(sid)
        print(f"pause marker {'cleared' if cleared else 'was not set'} for session {sid}")
        return 0
    info = context_window.describe(sid)
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(context_window.render_description(info))
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    """Worker health: alive / quiet (possibly stuck) / dead, per in-flight task."""
    from datetime import timedelta

    from middle_manager import health

    quiet_after = (
        timedelta(minutes=args.quiet_minutes)
        if args.quiet_minutes is not None
        else health.quiet_threshold()
    )
    from middle_manager import compose, plan_review
    from middle_manager.supervisor import version

    try:
        ping, down = version.probe()
        outdated = version.mismatch(ping) if ping is not None else None
    except Exception:  # noqa: BLE001 - health must report even when the check fails
        ping, down, outdated = None, None, None
    if (down or outdated) and not args.json:
        print(down or outdated)
    long_pass = health.long_maintenance_pass(ping)
    if long_pass and not args.json:
        print(long_pass)
    entries = health.check(quiet_after=quiet_after)
    tools = health.claude_tool_profile()
    stacks = compose.prunable_stacks()
    dispatch = health.dispatch_snapshot(stacks=stacks)
    plans = plan_review.all_awaiting()
    drift = health.capability_drift()
    deaths = health.supervisor_thread_deaths()
    unproven = health.unproven_workers()
    stopped_work = health.stopped_with_uncommitted_work()
    slots = health.unusable_slots()
    locks = health.stale_git_locks()
    # A launch the supervisor is preparing holds its new slot with no lease yet; with
    # no supervisor running there is none, and one that did not say is unknown.
    if ping is not None and isinstance(ping.get("launching"), list):
        launching: set[int] | None = set(ping["launching"])
    else:
        launching = set() if down == version.NOT_RUNNING else None
    held_slots = health.slots_maybe_held(launching=launching)
    forgeless = health.repos_without_forge()
    advisories = health.usage_advisories(unfinished=True)
    from middle_manager import daemon, watch, worker_push
    from middle_manager.state import init_db as _init_db

    push_guard = worker_push.guard_status()
    worker_pushes = worker_push.unseen(_init_db())
    forge_owed = worker_push.owed_checks(_init_db())

    # Running and ticking, hung, or not running at all, with the command that fixes it;
    # a heartbeat or listener left by older code is named in the same line.
    heartbeat = watch.heartbeat_report(_init_db())
    unproven_beat = [
        r.note() for r in (daemon.recorded("watch"), daemon.recorded(watch.FOLLOWER)) if r.unproven
    ]
    from middle_manager import awake

    slept = awake.recent_sleep_line(_init_db())
    unrecorded = watch.standing_unchecked_merges(_init_db())
    unsettled = watch.unsettled_branches(_init_db())
    if args.json:
        print(
            json.dumps(
                {
                    "workers": entries,
                    "claude_tools": tools,
                    "prunable_compose_stacks": stacks,
                    "dispatch": dispatch,
                    "plans_awaiting_review": plans,
                    "capability_drift": drift,
                    "supervisor_thread_deaths": deaths,
                    "unproven_workers": unproven,
                    "stopped_with_uncommitted_work": stopped_work,
                    "unusable_slots": slots,
                    "stale_git_locks": locks,
                    "slots_maybe_held": held_slots,
                    "worker_push_guard": push_guard,
                    "worker_pushes_unseen": worker_pushes,
                    "forge_checks_owed": forge_owed,
                    "supervisor_outdated": outdated,
                    "supervisor_not_running": down,
                    "supervisor_long_pass": long_pass,
                    "heartbeat": heartbeat,
                    "heartbeat_unproven": unproven_beat,
                    "last_sleep": slept,
                    "merges_not_recorded": unrecorded,
                    "branches_waiting_on_a_person": unsettled,
                    "repos_without_forge": forgeless,
                    "usage_advisories": advisories,
                },
                indent=2,
            )
        )
        return 0
    for said in unrecorded:
        print(f"merge: {said}")
    print(health.describe_claude_tools(tools))
    print(worker_push.describe_guard(push_guard))
    for entry in worker_pushes:
        print(worker_push.describe_unseen(entry))
    for entry in forge_owed:
        print(worker_push.describe_owed(entry))
    for entry in drift:
        print(health.describe_drift(entry))
    for plan in plans:
        print(f"plan awaiting review: {plan_review.describe_awaiting(plan)}")
    for death in deaths:
        print(health.describe_thread_death(death))
    for entry in unproven:
        print(health.describe_unproven_worker(entry, supervisor_outdated=bool(outdated)))
    print(heartbeat)
    if slept:
        print(f"sleep: {slept}")
    waiting_line = health.describe_unsettled(unsettled)
    if waiting_line:
        print(f"branches: {waiting_line}")
    for entry in stopped_work:
        print(health.describe_stopped_work(entry))
    for entry in slots:
        print(health.describe_unusable_slot(entry))
    for entry in locks:
        print(health.describe_stale_git_lock(entry))
    for entry in held_slots:
        print(health.describe_slot_maybe_held(entry))
    for repo in forgeless:
        said = health.describe_repo_without_forge(
            repo["name"], repo["waiting"], repo["registered_as"]
        )
        print(f"forge: {said}")
    for line in health.describe_usage_summary(advisories):
        print(line)
    pool = dispatch["pool"]
    if pool["known"]:
        print(f"worktree pool: {pool['free_slots']} of {pool['total_slots']} slot(s) free")
    else:
        print(f"worktree pool: no fixed capacity ({pool['backend']} backend)")
    print(compose.describe_prunable(stacks))
    if not entries:
        print("no workers in flight")
        return 0 if tools["ok"] else 1
    for e in entries:
        print(health.describe(e))
    troubled = [e for e in entries if e["verdict"] not in ("alive", "finishing")]
    return 1 if troubled or not tools["ok"] else 0


def _cmd_watch(args: argparse.Namespace) -> int:
    """The team heartbeat: one relayable line of state per tick, on a cadence."""
    from middle_manager import daemon, watch

    checked = getattr(args, "pid", None)
    not_it = getattr(args, "not_the_watch", None)
    if (checked is not None or not_it is not None) and not args.stop:
        print("--pid and --not-the-watch go with --stop", file=sys.stderr)
        return 2
    if args.stop:
        if checked is not None or not_it is not None:
            pid = checked if checked is not None else not_it
            outcome, command = daemon.settle_checked("watch", pid, stop_it=checked is not None)
            clear = f"`mm watch --stop --not-the-watch {pid}` clears the file"
            refused = {
                "not_named": (
                    f"run/watch.pid does not name a live pid {pid} that could not be proven"
                ),
                "not_a_watch": (
                    f"pid {pid} is running: {command}; that is not a Middle Manager watch, so "
                    f"it was not signalled; if it is not the heartbeat, {clear}"
                ),
                "unreadable": (
                    f"pid {pid}'s command line could not be read, so nothing proves it is a "
                    f"Middle Manager watch and it was not signalled; check it with `ps -p {pid}`; "
                    f"if it is not the heartbeat, {clear}"
                ),
            }
            if outcome != "done":
                print(
                    f"{refused[outcome]}; nothing was signalled and run/watch.pid is kept",
                    file=sys.stderr,
                )
                return 1
            print(
                f"stopped pid {pid} ({command}), the heartbeat from older code, and cleared "
                "run/watch.pid"
                if checked is not None
                else f"cleared run/watch.pid; pid {pid} was not signalled"
            )
            return 0
        # Long enough for the heartbeat to stop the tool groups it started first.
        found = daemon.stop("watch", grace=watch.REPLACE_GRACE_SECONDS)
        if found.pid:
            print(f"watch stopped (pid {found.pid})")
        elif found.unproven is None:
            print("no detached watch was running")
        if found.note():
            print(found.note())
        # The listener follows the heartbeat; left behind, it says HEARTBEAT STOPPED and
        # refuses the `--follow` that re-arms both. So the stop ends it too, only when
        # its pid is proven to be the listener, and says what it did.
        listener = daemon.recorded(watch.FOLLOWER)
        if listener.pid != os.getpid():  # never this process, whatever its file says
            listener = daemon.stop(watch.FOLLOWER)
        if listener.pid and listener.pid != os.getpid():
            print(f"listener stopped (pid {listener.pid}); `mm watch --follow` re-arms both")
        if listener.note():
            print(
                f"{listener.note()}; it was left running: end it (its harness task) before "
                "`mm watch --follow`"
            )
        return 1 if found.unproven is not None or listener.unproven is not None else 0
    if args.follow:
        return _follow_watch(args)
    if args.detach:
        return _detach_watch(args)
    try:
        return watch.run(
            interval=args.interval,
            once=args.once,
            as_json=args.json,
            exit_when_idle=args.exit_when_idle,
        )
    except watch.WatchOwned as exc:
        print(f"watch did not start: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


def _detach_watch(args: argparse.Namespace, *, quiet: bool = False) -> int:
    """Start the one durable heartbeat for this MM_HOME, or name the one already running.

    A heartbeat that is alive but has not ticked for ``watch.STALE_INTERVALS``
    intervals of awake time is replaced, and that is said even when ``quiet``: on
    2026-09-23 and 2026-10-06 a hung heartbeat made this refuse to start a new one,
    and a person found it about 45 minutes later each time (issue #103). Only a pid
    proven to be the heartbeat is stopped (``daemon.recorded``); an unproven one is
    reported and left alone, as before.
    """
    from middle_manager import daemon, watch

    def already(pid: int | None) -> int:
        if not quiet:
            print(
                "a watch is already running"
                + (f" (pid {pid})" if pid else "")
                + f"; log {daemon.log_path('watch')}"
            )
        return 0

    found = daemon.recorded("watch")
    if found.pid is not None:
        stale = watch.staleness(found.pid)
        if stale is None:
            return already(found.pid)
        stopped = daemon.stop("watch", grace=watch.REPLACE_GRACE_SECONDS)
        if stopped.pid != found.pid:
            # No longer proven to be that heartbeat: nothing was signalled.
            print(
                f"watch did not start: pid {found.pid} was {watch.describe_stale(stale)}, "
                "but it could not be proven to be the heartbeat when it was to be stopped"
                + (f" ({stopped.note()})" if stopped.note() else "")
                + "; `mm status` says what runs now",
                file=sys.stderr,
            )
            return 1
        print(
            f"replaced the heartbeat: pid {found.pid} was {watch.describe_stale(stale)}, "
            "so it was stopped; a new one starts now"
        )
        # Its lock is let go as it exits; the start below asks for it again.
        deadline = time.monotonic() + watch.REPLACE_GRACE_SECONDS
        while watch.heartbeat_running() and time.monotonic() < deadline:
            time.sleep(0.05)
    elif found.unproven is not None:
        # A heartbeat from older code holds no lock: starting one now would run a
        # second heartbeat beside it, saying everything twice.
        print(f"watch did not start: {found.note()}", file=sys.stderr)
        return 1

    def body(ready) -> None:
        import signal as _signal

        def _terminate(*_args) -> None:
            raise KeyboardInterrupt

        # The owner lock is taken before the launcher hears "ok": two starts at
        # once cannot both pass the pid check above and both run.
        try:
            lock_fd = watch.acquire_owner_lock()
        except watch.WatchOwned as exc:
            ready(f"refused: {exc}")
            return
        _signal.signal(_signal.SIGTERM, _terminate)
        ready("ok")
        try:
            with contextlib.suppress(KeyboardInterrupt):
                watch.run(
                    interval=args.interval,
                    as_json=args.json,
                    exit_when_idle=args.exit_when_idle,
                    detached=True,
                )
        finally:
            os.close(lock_fd)

    try:
        pid, log = daemon.detach("watch", body)
    except daemon.DetachError as exc:
        if "a watch already runs" in str(exc):
            # A watch in a terminal holds the lock without a pid file; name it as is.
            if not quiet:
                print(str(exc).removeprefix("refused: "))
            return 0
        print(f"watch did not start: {exc}", file=sys.stderr)
        return 1
    if not quiet:
        print(f"watch started detached (pid {pid}); ticks go to {log}; `mm watch --stop` ends it")
    return 0


#: How often a listener looks for new heartbeat lines, in seconds.
FOLLOW_POLL_SECONDS = 1.0


def _follow_watch(args: argparse.Namespace, *, sleep=time.sleep, out=None, polls=None) -> int:
    """`mm watch --follow`: the listener the manager arms in its harness.

    The detached watch is the durable heartbeat; its ticks go to a log nobody
    reads, so nothing wakes the manager unless something prints them where the
    harness is listening. This is that: it starts the detached watch when none is
    running, prints each new line of its log as it lands, and records its pid so
    `mm status` can say when nothing is listening. Losing it orphans nothing: the
    heartbeat keeps running, and a re-armed listener first prints what the heartbeat
    said while it was gone (``watch.follow_start``).
    """
    from middle_manager import daemon, watch

    out = out or sys.stdout
    not_it = getattr(args, "not_the_listener", None)
    if (
        not_it is not None
        and daemon.settle_checked(watch.FOLLOWER, not_it, stop_it=False)[0] != "done"
    ):
        print(
            f"run/{watch.FOLLOWER}.pid does not name a live pid {not_it} that could not be "
            "proven; nothing was changed",
            file=sys.stderr,
        )
        return 1
    listener = daemon.recorded(watch.FOLLOWER)
    if listener.unproven is not None:
        print(f"listener not armed: {listener.note()}", file=sys.stderr)
        return 1
    other = listener.pid
    if other is not None and other != os.getpid():
        # Two listeners would share one place in the log: the one nobody reads would
        # move it past a line the manager then never sees on its replay.
        print(
            f"a listener is already following the heartbeat (pid {other}); its ticks go "
            f"wherever it was started. Stop it (`kill {other}`) and arm this one again",
            file=sys.stderr,
        )
        return 1
    if _detach_watch(args, quiet=True) != 0:
        return 1
    log = daemon.log_path("watch")
    log.parent.mkdir(parents=True, exist_ok=True)
    me = os.getpid()
    daemon.write_pid_file(watch.FOLLOWER)
    position, skipped = watch.follow_start(log)
    print(f"following the heartbeat at {log} (pid {me}); a tick wakes you", file=out, flush=True)
    if skipped:
        print(
            f"SKIPPED: bytes {position - skipped}-{position} of {log} were said while no "
            f"listener was attached and are too many to replay here; read them there "
            f"(e.g. `tail -c +{position - skipped + 1} {log} | head -c {skipped}`)",
            file=out,
            flush=True,
        )
    inode = log.stat().st_ino if log.exists() else None
    if inode is not None and not skipped:
        watch.save_follow_offset(log, position)  # from here on, nothing is missed
    stopped_said = False
    # A harness ends its background monitor with SIGTERM: treat it like Ctrl-C, so
    # the pid it recorded goes with it and `mm status` stops counting it as listening.
    import signal as _signal

    def _terminate(*_args) -> None:
        raise KeyboardInterrupt

    previous_term = None
    with contextlib.suppress(ValueError):  # not the main thread: leave signals alone
        previous_term = _signal.signal(_signal.SIGTERM, _terminate)
    try:
        while polls is None or polls > 0:
            if polls is not None:
                polls -= 1
            owner = daemon.running_pid(watch.FOLLOWER)
            if owner is None:
                daemon.write_pid_file(watch.FOLLOWER)
                owner = me
            info = log.stat() if log.exists() else None
            size = info.st_size if info is not None else 0
            if info is not None and (info.st_ino != inode or size < position):
                # The log was replaced: read the new one from its start.
                inode, position = info.st_ino, 0
            if size > position:
                with open(log, encoding="utf-8", errors="replace") as fh:
                    fh.seek(position)
                    chunk = fh.read()
                    if skipped and position and "\n" in chunk:
                        chunk = chunk.split("\n", 1)[1]  # start on a whole line
                    skipped = 0
                    position = fh.tell()
                out.write(chunk)
                out.flush()
                if owner == me:  # only the listener of record keeps the place
                    watch.save_follow_offset(log, position)
            if not watch.heartbeat_running():
                if not stopped_said:
                    print(
                        "HEARTBEAT STOPPED: no detached watch is running; "
                        "`mm watch --detach` starts it again",
                        file=out,
                        flush=True,
                    )
                    stopped_said = True
            else:
                stopped_said = False
            sleep(FOLLOW_POLL_SECONDS)
    except KeyboardInterrupt:
        pass
    finally:
        if previous_term is not None:
            _signal.signal(_signal.SIGTERM, previous_term)
        if daemon.running_pid(watch.FOLLOWER) == me:
            with contextlib.suppress(OSError):
                daemon.pid_path(watch.FOLLOWER).unlink()
    return 0


def _cmd_watermark(args: argparse.Namespace) -> int:
    """The newest processed timestamp per external record, so a sweep reads only what is new."""
    from middle_manager import watermarks
    from middle_manager.state import init_db

    conn = init_db()
    if args.watermark_cmd == "set":
        try:
            stored, previous = watermarks.set_watermark(
                conn, args.key, args.timestamp, note=args.note
            )
        except watermarks.WatermarkError as exc:
            print(f"watermark set: {exc}", file=sys.stderr)
            return 1
        if previous is None:
            print(f"{args.key}: watermark {stored} (was unset)")
        elif stored < previous:
            print(
                f"{args.key}: watermark {stored} (moved back from {previous}; "
                "the next sweep re-reads)"
            )
        else:
            print(f"{args.key}: watermark {stored} (was {previous})")
        return 0
    if args.watermark_cmd in ("get", "show"):
        row = watermarks.get_watermark(conn, args.key)
        if row is None:
            print(
                f"no watermark for {args.key} — the first sweep reads everything, then "
                f"`mm watermark set {args.key} <newest comment timestamp>`",
                file=sys.stderr,
            )
            return 1
        if args.json:
            print(json.dumps(dict(row), indent=2))
        else:
            print(row["watermark"])
        return 0
    if args.watermark_cmd == "clear":
        if watermarks.delete_watermark(conn, args.key):
            print(f"{args.key}: watermark cleared; the next sweep reads everything")
            return 0
        print(f"no watermark for {args.key}", file=sys.stderr)
        return 1
    rows = watermarks.list_watermarks(conn)
    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2))
        return 0
    if not rows:
        print("no watermarks recorded")
        return 0
    for row in rows:
        note = f"  {row['note']}" if row["note"] else ""
        print(f"{row['watermark']}  recorded {row['recorded_at']}  {row['key']}{note}")
    return 0


def _cmd_todo(args: argparse.Namespace) -> int:
    """The manager's intent ledger: what's next and what's waiting on whom."""
    from middle_manager import board

    try:
        if args.todo_cmd == "add":
            todo_id = board.add(
                args.text, run_id=args.run_id, task_id=args.task_id, blocked_on=args.blocked_on
            )
            print(f"todo #{todo_id} added")
            return 0
        if args.todo_cmd == "done":
            for todo_id in args.ids:
                board.done(todo_id)
            print("done: " + ", ".join(f"#{i}" for i in args.ids))
            return 0
        if args.todo_cmd == "drop":
            for todo_id in args.ids:
                board.drop(todo_id)
            print("dropped: " + ", ".join(f"#{i}" for i in args.ids))
            return 0
        if args.todo_cmd == "reopen":
            board.reopen(args.id)
            print(f"todo #{args.id} reopened")
            return 0
        if args.todo_cmd == "block":
            board.block(args.id, args.on)
            print(f"todo #{args.id} waiting on {args.on}")
            return 0
        if args.todo_cmd == "unblock":
            board.unblock(args.id)
            print(f"todo #{args.id} unblocked")
            return 0
        if args.todo_cmd == "edit":
            board.edit(args.id, args.text)
            print(f"todo #{args.id} updated")
            return 0
        if args.todo_cmd == "list":
            from middle_manager.state import init_db, store

            conn = init_db()
            status = None if args.all else "open"
            rows = [
                board.todo_dict(r)
                for r in store.list_todos(conn, status=status, run_id=args.run_id)
            ]
            if args.json:
                print(json.dumps(rows, indent=2))
                return 0
            if not rows:
                print("no open todos" if not args.all else "no todos")
                return 0
            for t in rows:
                mark = {"open": "[ ]", "done": "[x]", "dropped": "[-]"}.get(t["status"], "[?]")
                why = f" (closed by mm: {t['closed_reason']})" if t.get("closed_reason") else ""
                print(f"{mark} {board.todo_line(t)[2:]}{why}")
            return 0
    except board.TodoError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("no todo subcommand given", file=sys.stderr)
    return 2


def _cmd_board(args: argparse.Namespace) -> int:
    """Render the work board from the ledger + live state (and refresh the projection)."""
    from middle_manager import board

    text = board.write_board() if args.write else board.render_board()
    print(text, end="")
    return 0


def _cmd_progress(args: argparse.Namespace) -> int:
    """A worker's structured progress report (also usable by the manager to inspect)."""
    from middle_manager import progress

    if args.phase is None:
        if args.history:
            entries = progress.history(args.task_id)
            if args.json:
                print(json.dumps(entries, indent=2))
                return 0
            if not entries:
                print(f"task {args.task_id}: no progress reported")
            for e in entries:
                print(f"{e['at']} · {progress.describe(e)}")
            return 0
        latest = progress.latest(args.task_id)
        if args.json:
            print(json.dumps(latest, indent=2))
            return 0
        print(f"task {args.task_id}: {progress.describe(latest)}")
        return 0
    try:
        progress.record(args.task_id, phase=args.phase, note=args.note or "")
    except progress.ProgressError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"task {args.task_id}: {args.phase} recorded")
    return 0


def _cmd_receipt(args: argparse.Namespace) -> int:
    """Run one command with a task's environment and retain its output and result."""
    from middle_manager import receipt

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    try:
        result = receipt.run(args.task_id, command)
    except receipt.ReceiptError as exc:
        print(f"receipt: {exc}", file=sys.stderr)
        return 1
    print(f"receipt: {result.output_path}")
    return result.exit_code


def _cmd_reflect(args: argparse.Namespace) -> int:
    """A worker's end-of-task reflection: its self-assessment and its assessment of the manager."""
    from middle_manager import reflections

    if args.self_note is None and args.manager_note is None:
        entries = reflections.history(args.task_id)
        if args.json:
            print(json.dumps(entries, indent=2))
            return 0
        print(reflections.render(entries, heading=f"# task {args.task_id} — reflections"), end="")
        return 0
    try:
        reflections.record(args.task_id, self_note=args.self_note, manager_note=args.manager_note)
    except reflections.ReflectionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"task {args.task_id}: reflection recorded")
    return 0


def _cmd_assessment(args: argparse.Namespace) -> int:
    from middle_manager import assessments
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.assessment_cmd == "tick":
            cycle = assessments.ensure_due(conn, force=args.force)
            if args.json:
                print(json.dumps(cycle, indent=2))
            elif cycle is None:
                print("no assessment due")
            else:
                print(f"assessment {cycle['id']} {cycle['status']} (trigger: {cycle['trigger']})")
            return 0
        if args.assessment_cmd == "status":
            row = assessments.latest_cycle(conn)
            if row is None:
                print("no assessments yet")
                return 0
            cycle = assessments.cycle_dict(conn, int(row["id"]))
            if args.json:
                print(json.dumps(cycle, indent=2))
            else:
                print(
                    f"assessment {cycle['id']}: {cycle['status']} "
                    f"(trigger: {cycle['trigger']}, actions: {len(cycle['actions'])})"
                )
            return 0
        if args.assessment_cmd == "show":
            cycle_id = args.id
            if cycle_id is None:
                row = assessments.latest_cycle(conn)
                if row is None:
                    print("no assessments yet")
                    return 0
                cycle_id = int(row["id"])
            cycle = assessments.cycle_dict(conn, cycle_id)
            if args.json:
                print(json.dumps(cycle, indent=2))
            else:
                print(assessments.assessment_prompt(cycle))
            return 0
        if args.assessment_cmd == "complete":
            actions: list[dict] = []
            if args.action_json:
                decoded = json.loads(args.action_json)
                if not isinstance(decoded, list) or not all(isinstance(x, dict) for x in decoded):
                    raise assessments.AssessmentError(
                        "--action-json must be a JSON list of objects"
                    )
                actions = decoded
            cycle = assessments.complete(
                args.id,
                summary=args.summary,
                strengths=args.strength,
                weaknesses=args.weakness,
                actions=actions,
                conn=conn,
            )
            print(
                f"assessment {cycle['id']} recorded; align {len(cycle['actions'])} "
                "proposed actions with the user"
            )
            return 0
        if args.assessment_cmd == "align":
            cycle = assessments.align(
                args.id, decision=args.decision, notes=args.notes or "", conn=conn
            )
            print(f"assessment {cycle['id']} {cycle['status']} ({args.decision})")
            return 0
    except (assessments.AssessmentError, json.JSONDecodeError) as exc:
        print(f"assessment failed: {exc}", file=sys.stderr)
        return 1
    return 2


def _cmd_decision(args: argparse.Namespace) -> int:
    from middle_manager import decisions
    from middle_manager.state import init_db

    conn = init_db()
    if args.decision_cmd == "list":
        rows = decisions.list_decisions(conn, include_inactive=args.all)
        if not rows:
            print("no decisions recorded")
            return 0
        for d in rows:
            flags = []
            if d["superseded_by"]:
                flags.append(f"superseded->{d['superseded_by']}")
            if d["invalidated"]:
                flags.append("invalidated")
            tag = f" [{', '.join(flags)}]" if flags else ""
            said = f' "{d["rationale"]}"' if d.get("rationale") else ""
            when = f" ({d['created_at'][:10]})" if d.get("created_at") else ""
            print(
                f"{d['id']:>3} ({d['scope']}) {d['question']!r} -> {d['answer']!r}{said}{when}{tag}"
            )
        return 0
    if args.decision_cmd == "invalidate":
        decisions.invalidate(conn, args.id)
        print(f"invalidated decision {args.id}")
        return 0
    if args.decision_cmd == "forget":
        decisions.forget(conn, args.id)
        print(f"forgot decision {args.id}")
        return 0
    print("no decision subcommand given", file=sys.stderr)
    return 2


def _cmd_usage(args: argparse.Namespace) -> int:
    from middle_manager.state import init_db, store

    conn = init_db()
    if store.get_run(conn, args.run_id) is None:
        print(f"run {args.run_id} not found", file=sys.stderr)
        return 1
    rows = store.usage_by_profile(conn, args.run_id)
    totals = store.usage_totals(conn, args.run_id)
    if not rows:
        print(f"run {args.run_id}: no usage recorded")
        return 0
    print(f"run {args.run_id} usage by profile:")
    for r in rows:
        model = r["model"] or "(default)"
        reasoning = r["reasoning"] or "-"
        print(
            f"  {r['provider']}/{model}@{reasoning}: "
            f"{r['input_tokens']} in / {r['output_tokens']} out ({r['calls']} call(s))"
        )
    print(f"total: {totals['input_tokens']} in / {totals['output_tokens']} out")
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    from middle_manager.supervisor.client import SupervisorClient, SupervisorUnavailable

    client = SupervisorClient()
    try:
        resp = client.reconcile()
    except SupervisorUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not resp.get("ok"):
        print(f"reconcile failed: {resp.get('error')}", file=sys.stderr)
        return 1
    findings = resp.get("reconciled", [])
    if not findings:
        print("nothing to reconcile")
    else:
        for f in findings:
            print(f"task {f['task_id']}: {f['action']}")
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    from middle_manager.config import ConfigError, load_config
    from middle_manager.manager import ManagerLaunchError, build_launch, start

    try:
        config = load_config()
    except ConfigError:
        config = None

    provider = args.provider
    if provider is None and config is None:
        # Unconfigured and no override: pick a detected, authenticated harness so
        # the manager can launch and walk the user through setup conversationally.
        from middle_manager.setup.discovery import discover, usable_harnesses

        usable = usable_harnesses(discover())
        if not usable:
            print(
                "no authenticated Claude/Codex harness detected; install one and "
                "sign in, then run `mm start` (see `mm doctor`)",
                file=sys.stderr,
            )
            return 1
        provider = usable[0]

    try:
        launch = build_launch(
            config=config,
            provider=provider,
            model=args.model,
            reasoning=args.reasoning,
            objective=args.objective,
        )
    except ManagerLaunchError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"provider: {launch.provider}")
        print(f"model:    {launch.model or '(harness default)'}")
        print(f"cwd:      {launch.cwd}")
        print("PATH:     " + launch.env["PATH"].split(os.pathsep)[0] + " (prepended)")
        print("argv:     " + " ".join(launch.argv))
        return 0

    try:
        start(launch)  # replaces this process; does not return on success
    except ManagerLaunchError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _say_supervisor_first() -> dict | None:
    """Print, as the first line, a supervisor that is not running or runs other code.

    With no supervisor nothing launches, resumes or records a turn, so every status
    surface says that before anything else, with the one command that fixes it.
    Between an update and the restart, the new CLI talks to the old supervisor; that
    is said first too. Returns the supervisor's ping, None when it did not answer.
    Never fails the command.
    """
    try:
        from middle_manager.supervisor import version

        ping, down = version.probe()
        first = down or (version.mismatch(ping) if ping is not None else None)
    except Exception:  # noqa: BLE001 - a status surface must never crash on this check
        return None
    if first:
        print(first)
    return ping


def _status_app_line(ping: dict | None) -> str:
    """Where the Command Center answers, only when something answers there."""
    from middle_manager.config import app_off_reason, app_policy

    policy = app_policy()
    if not policy.enabled:
        return f"app:     off ({app_off_reason()})"
    if ping is None:
        return "app:     not running (it runs inside the supervisor: `mm supervisor start`)"
    if "app_url" not in ping:  # a supervisor too old to say: what the config asks for
        return f"app:     http://127.0.0.1:{policy.port}/"
    if ping.get("app_url"):
        from middle_manager.command_center import server

        return f"app:     {ping['app_url']} (desktop app: {server.app_link('/')})"
    return f"app:     not running ({ping.get('app_error') or 'it did not start'})"


def _cmd_status_needs_me() -> int:
    """Every task waiting on the user, oldest wait first: the heartbeat names only a day's."""
    from datetime import UTC, datetime

    from middle_manager import health, plan_review, watch
    from middle_manager.state import init_db

    conn = init_db()
    now = datetime.now(UTC)
    # A plan awaiting review gates the worker's resume and steer: the heartbeat names
    # it under "needs me", so this list, which its count line points at, has it too,
    # one row per task however many things the task waits on.
    rows = watch.needs_me_rows(watch.needs_me_statuses(conn), plan_review.all_awaiting(conn), now)
    if not rows:
        print("needs me: nothing is waiting on you")
        return 0

    def waited(at: object) -> str:
        try:
            since = datetime.fromisoformat(str(at))
        except (TypeError, ValueError):
            return ""
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        return f" for {health.humanize(int((now - since).total_seconds()))}"

    def oldest(row: dict) -> tuple[str, int]:
        waits = [str(at) for at in (row["since"], row["plan_since"]) if at is not None]
        return (min(waits), row["id"])

    print(f"needs me: {len(rows)} task(s), oldest wait first")
    for row in sorted(rows, key=oldest):
        task_id = row["id"]
        words, commands = [], []
        if row["status"] != watch.PLAN_AWAITING:
            words.append(f"{row['status']}{waited(row['since'])}")
        if row["plan_since"] is not None:
            words.append(f"{watch.PLAN_AWAITING}{waited(row['plan_since'])}")
            commands.append(f"`mm review plan {task_id}`")
        if row["status"] != watch.PLAN_AWAITING:
            commands.append(f"`mm task show {task_id}`")
        print(f'  task {task_id} {", ".join(words)}: "{row["title"]}" ({", ".join(commands)})')
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    if getattr(args, "needs_me", False):
        return _cmd_status_needs_me()
    from middle_manager.paths import config_path, mm_home
    from middle_manager.repos import list_repos

    ping = _say_supervisor_first()
    print(f"mm home: {mm_home()}")
    print(f"config:  {'present' if config_path().exists() else 'missing (run mm setup)'}")
    try:
        repos = list_repos()
        print(f"repos:   {len(repos)} registered")
    except Exception:  # noqa: BLE001 - status must never crash
        print("repos:   (state not initialized)")
    try:
        from middle_manager import board, health
        from middle_manager.state import init_db, store

        conn = init_db()
        marks = ",".join("?" for _ in (*board.IN_FLIGHT, *board.NEEDS_ME))
        counts = dict(
            conn.execute(
                f"SELECT status, COUNT(*) FROM tasks WHERE status IN ({marks}) GROUP BY status",
                (*board.IN_FLIGHT, *board.NEEDS_ME),
            ).fetchall()
        )
        running = sum(counts.get(k, 0) for k in board.IN_FLIGHT)
        waiting = sum(counts.get(k, 0) for k in board.NEEDS_ME)
        print(f"tasks:   {running} in flight, {waiting} waiting on me")
        from middle_manager import watch as _watch

        print(_watch.heartbeat_report(conn))
        from middle_manager import awake

        slept = awake.recent_sleep_line(conn)
        if slept:
            print(f"sleep:   {slept}")
        for said in _watch.standing_unchecked_merges(conn):
            print(f"merge:   {said}")
        nxt = board.next_steps(conn)
        blocked = board.waiting(conn)
        print(f"todos:   {len(nxt)} next, {len(blocked)} waiting")
        from middle_manager.command_center import wake

        asks = wake.pending(conn)
        print(
            _status_app_line(ping)
            + (f" ({len(asks)} browser request(s) waiting: `mm app pending`)" if asks else "")
        )
        for t in nxt[:3]:
            print(f"  next:  #{t['id']} {t['text']}")
        for advisory in health.usage_advisories(conn):
            print(health.describe_usage_advisory(advisory))
        from middle_manager import worker_push

        for pushed in worker_push.unseen(conn):
            print(worker_push.describe_unseen(pushed))
        for entry in worker_push.owed_checks(conn):
            print(worker_push.describe_owed(entry))
        _ = store
    except Exception:  # noqa: BLE001 - status must never crash
        pass
    try:
        from middle_manager import health
        from middle_manager.state import init_db

        entries = health.check(init_db(), quiet_after=health.quiet_threshold())
        dead = [e for e in entries if e["verdict"] == "dead"]
        quiet = [e for e in entries if e["verdict"] == "quiet"]
        finishing = [e for e in entries if e["verdict"] == "finishing"]
        if finishing:
            ids = ", ".join(str(e["task_id"]) for e in finishing)
            print(f"health:  finishing its turn (committing, pushing) — task(s) {ids}")
        if dead:
            ids = ", ".join(str(e["task_id"]) for e in dead)
            print(
                f"INCIDENT: {len(dead)} worker process(es) gone with no result — task(s) {ids}; "
                "`mm reconcile` then `mm resume <id>`"
            )
        if quiet:
            ids = ", ".join(str(e["task_id"]) for e in quiet)
            print(f"health:  {len(quiet)} quiet worker(s) — task(s) {ids}; see `mm health`")
    except Exception:  # noqa: BLE001 - status must never crash
        pass
    try:
        from middle_manager import assessments
        from middle_manager.state import init_db

        row = assessments.latest_cycle(init_db())
        if row is not None and row["status"] in assessments.OPEN_STATUSES:
            print(f"review:  assessment {row['id']} {row['status']}")
    except Exception:  # noqa: BLE001 - status must never crash
        pass
    try:
        from middle_manager import deck, deck_page
        from middle_manager.state import init_db

        waiting = deck.waiting_count(init_db())
        if waiting:
            path = deck_page.deck_path()
            print(f"deck:    {waiting} card(s) wait on you — `mm deck` renders {path}")
    except Exception:  # noqa: BLE001 - status must never crash
        pass
    return 0


def _collect_overrides(args: argparse.Namespace) -> dict:
    keys = (
        "manager_provider",
        "manager_model",
        "manager_reasoning",
        "worker_provider",
        "worker_max_model",
        "worker_max_reasoning",
        "worker_default_model",
        "worker_default_reasoning",
        "worker_max_concurrent",
        "cost_posture",
        "forge",
        "twg_path",
    )
    return {k: getattr(args, k) for k in keys if getattr(args, k, None) is not None}


def _add_profile_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--manager-provider", dest="manager_provider")
    parser.add_argument("--manager-model", dest="manager_model")
    parser.add_argument("--manager-reasoning", dest="manager_reasoning")
    parser.add_argument("--worker-provider", dest="worker_provider")
    parser.add_argument("--worker-max-model", dest="worker_max_model")
    parser.add_argument("--worker-max-reasoning", dest="worker_max_reasoning")
    parser.add_argument("--worker-default-model", dest="worker_default_model")
    parser.add_argument("--worker-default-reasoning", dest="worker_default_reasoning")
    parser.add_argument("--worker-max-concurrent", dest="worker_max_concurrent", type=int)
    parser.add_argument("--cost-posture", dest="cost_posture")


def _add_forge_flags(parser: argparse.ArgumentParser, *, dest: str) -> None:
    parser.add_argument(
        "--forge",
        dest=dest,
        choices=["github", "bitbucket"],
        default=None,
        help="code host: github uses gh (the default); bitbucket uses Atlassian's `twg bb`",
    )
    parser.add_argument(
        "--twg-path",
        dest="twg_path",
        default=None,
        help="the twg executable, when it is not on PATH or in ~/.local/bin",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mm", description="Middle Manager control plane")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("version", help="print version").set_defaults(func=_cmd_version)

    hygiene_p = sub.add_parser(
        "hygiene", help="keep private names out of changes contributed to Middle Manager"
    )
    hygiene_sub = hygiene_p.add_subparsers(dest="hygiene_cmd", required=True)
    hcheck = hygiene_sub.add_parser(
        "check",
        help=(
            "scan added lines, commit messages, issues and pull request text for private "
            "names, emails and home paths"
        ),
    )
    hcheck.add_argument("--staged", action="store_true", help="the staged diff (the default)")
    hcheck.add_argument("--range", help="a revision range: its added lines and commit messages")
    hcheck.add_argument("--message-file", help="a commit message file (the commit-msg hook)")
    hcheck.add_argument(
        "--text-file",
        action="append",
        help="a whole file, every line: an issue's title and body, a pull request description",
    )
    hcheck.add_argument("--quiet", action="store_true", help="print nothing when clean")
    hcheck.set_defaults(func=_cmd_hygiene_check)

    doctor = sub.add_parser("doctor", help="environment and config diagnostics")
    doctor.add_argument("--json", action="store_true", help="machine-readable output")
    doctor.set_defaults(func=_cmd_doctor)

    setup = sub.add_parser("setup", help="configure manager profile and worker ceiling")
    setup.add_argument(
        "--non-interactive",
        action="store_true",
        help="write config from flags/defaults without prompting",
    )
    setup.add_argument(
        "--skip-tools",
        dest="skip_tools",
        action="store_true",
        help="do not provision companion tools during setup",
    )
    setup.add_argument(
        "--statusline",
        dest="statusline",
        action="store_true",
        help="add one line to your existing status line script so it records the context "
        "left exactly (a backup is kept). Without it, setup changes no status line you have: "
        "it sets mm's own only when there is none at any level, and the figure is otherwise "
        "estimated from the transcript",
    )
    setup.add_argument(
        "--reset",
        action="store_true",
        help="rebuild an existing config from defaults and flags (the old file is kept "
        "as config.toml.bak); without it, setup keeps the config and changes only the "
        "flags given",
    )
    _add_profile_flags(setup)
    _add_forge_flags(setup, dest="forge")
    setup.set_defaults(func=_cmd_setup)

    tools = sub.add_parser("tools", help="provision and inspect companion tools")
    tsub = tools.add_subparsers(dest="tools_cmd", required=True)
    tinstall = tsub.add_parser("install", help="download/verify pinned companions into .mm/tools")
    tinstall.add_argument("names", nargs="*", help="specific companions (default: all)")
    tinstall.add_argument("--force", action="store_true", help="reinstall even if present")
    tsub.add_parser("status", help="show companion availability")
    tools.set_defaults(func=_cmd_tools)

    config = sub.add_parser("config", help="inspect or change configuration")
    csub = config.add_subparsers(dest="config_cmd", required=True)
    csub.add_parser("show", help="print the current config")
    models = csub.add_parser("models", help="rerun discovery and change model profiles")
    _add_profile_flags(models)
    forge_cfg = csub.add_parser(
        "forge", help="choose the code host: GitHub through gh (default) or Bitbucket through twg"
    )
    _add_forge_flags(forge_cfg, dest="kind")
    authority = csub.add_parser("authority", help="change standing authority")
    authority.add_argument(
        "--allow-merge",
        dest="allow_merge",
        action="store_true",
        default=None,
        help="grant standing merge authority (off by default)",
    )
    authority.add_argument("--no-allow-merge", dest="allow_merge", action="store_false")
    authority.add_argument(
        "--quote",
        help="the user's own words granting merge authority (required with --allow-merge; "
        "recorded as a decision with today's date)",
    )
    assessments_cfg = csub.add_parser("assessments", help="change review cadence")
    assessments_cfg.add_argument("--enabled", dest="enabled", action="store_true", default=None)
    assessments_cfg.add_argument("--disabled", dest="enabled", action="store_false")
    assessments_cfg.add_argument("--completed-runs", type=int, default=None)
    assessments_cfg.add_argument("--max-days", type=int, default=None)
    assessments_cfg.add_argument("--cooldown-days", type=int, default=None)
    assessments_cfg.add_argument("--minimum-runs", type=int, default=None)
    assessments_cfg.add_argument("--failure-trigger-count", type=int, default=None)
    assessments_cfg.add_argument("--max-actions", type=int, default=None)
    claude_cfg = csub.add_parser("claude", help="the tool profile Claude workers launch with")
    claude_cfg.add_argument(
        "--allowed-tools",
        dest="allowed_tools",
        default=None,
        help="comma-separated Claude Code tool patterns, e.g. 'Read,Edit,Bash(git:*)'",
    )
    claude_cfg.add_argument(
        "--reset", action="store_true", help="restore the documented default profile"
    )
    from middle_manager.config import CLAUDE_PERMISSION_MODES

    claude_cfg.add_argument(
        "--permission-mode",
        dest="permission_mode",
        choices=CLAUDE_PERMISSION_MODES,
        default=None,
        help="how a Claude worker's commands are approved (default acceptEdits, which relies "
        "on the allowlist). auto hands each command to Claude Code's auto-mode reviewer; use "
        "it where a managed policy (allowManagedPermissionRulesOnly) makes Claude Code ignore "
        "--allowedTools",
    )

    context_cfg = csub.add_parser(
        "context", help="when the manager is told its context is running low"
    )
    context_cfg.add_argument(
        "--save-at",
        dest="save_at",
        type=int,
        default=None,
        help="percent of context left at which the manager starts no new work and hands off "
        "(default 40)",
    )
    context_cfg.add_argument(
        "--pause-at",
        dest="pause_at",
        type=int,
        default=None,
        help="percent left at which the pickup is made final and peers are paused (default 15)",
    )
    context_cfg.add_argument(
        "--window-tokens",
        dest="window_tokens",
        type=int,
        default=None,
        help="the auto-compact window, in tokens, for estimates from the transcript when no "
        "status line has recorded the figure (0: detect it)",
    )

    health_cfg = csub.add_parser("health", help="change the worker quiet threshold")
    health_cfg.add_argument("--quiet-minutes", dest="quiet_minutes", type=int, default=None)
    health_cfg.add_argument("--plan-minutes", dest="plan_minutes", type=int, default=None)
    health_cfg.add_argument("--max-stale-stacks", dest="max_stale_stacks", type=int, default=None)
    health_cfg.add_argument(
        "--turn-limit",
        dest="turn_limit",
        type=_turn_limit_arg,
        default=None,
        help=(
            "how long one worker turn may run, from its launch, before the supervisor "
            "stops it (resumable): '4h' (the default), '90m', '45s'; 0 is the default; "
            "'none' for no limit"
        ),
    )
    health_cfg.add_argument(
        "--min-free-gb",
        dest="min_free_gb",
        type=_floor_gb,
        default=None,
        help="free disk space (GB) a launch that creates or rebuilds a worktree needs "
        "(default 5; every launch needs 1 GB whatever this says); MM_MIN_FREE_GB on one "
        "command overrides it for that command",
    )
    config.set_defaults(func=_cmd_config)

    repo = sub.add_parser("repo", help="register and sync repositories")
    rsub = repo.add_subparsers(dest="repo_cmd", required=True)
    add = rsub.add_parser("add", help="register a repository")
    add.add_argument("url", help="repository URL or local path")
    add.add_argument(
        "--forge-url",
        dest="forge_url",
        default=None,
        help=(
            "where pull requests for this repo are opened; required when registering "
            "a local path whose own origin is not a forge"
        ),
    )
    add.add_argument("--name", default=None, help="override the derived name")
    add.add_argument(
        "--sparse",
        nargs="*",
        default=None,
        metavar="DIR",
        help=(
            "large repo: a partial, sparse (cone-mode) clone that materializes only these "
            "directories, in the base clone and every worker worktree; bare --sparse is "
            "root files only. Workers widen with `git sparse-checkout add <dir>`"
        ),
    )
    add.add_argument(
        "--depth",
        type=int,
        default=None,
        metavar="N",
        help=(
            "huge repo: a shallow clone of the default branch's last N commits (--depth 1 is "
            "the latest commit only) instead of its full history; combine with --sparse"
        ),
    )
    rsub.add_parser("list", help="list registered repositories")
    sync = rsub.add_parser(
        "sync",
        help="fetch, fast-forward the base clone's default branch, and record that commit",
    )
    sync.add_argument("name", help="registered repository name")
    sync.add_argument(
        "--clean-stray-mm",
        dest="clean_stray_mm",
        action="store_true",
        help="remove a stray .mm/ directory that an mm command created inside the base clone",
    )
    rules = rsub.add_parser(
        "rules",
        help=(
            "list the repo's own rule files (AGENTS.md, CONTRIBUTING, CODEOWNERS, CI, hooks, "
            "...) at the remote default branch's tip, and which changed since you last read them"
        ),
    )
    rules.add_argument("name", help="registered repository name")
    rules.add_argument(
        "--read",
        nargs="+",
        default=None,
        metavar="PATH",
        help="record that you read these rule files, at the version the last scan listed",
    )
    rules.add_argument(
        "--read-all",
        dest="read_all",
        action="store_true",
        help="record every listed rule file as read",
    )
    rules.add_argument(
        "--note",
        nargs=2,
        default=None,
        metavar=("PATH", "TEXT"),
        help="store a one-line note on what a rule file governs (empty text clears it)",
    )
    rules.add_argument("--json", action="store_true", help="print the result as JSON")
    prov = rsub.add_parser(
        "provision",
        help=(
            "what a fresh worktree for this repo gets before its worker starts "
            "(no flags: show what is configured)"
        ),
    )
    prov.add_argument("name", help="registered repository name")
    prov.add_argument(
        "--command",
        default=None,
        help='shell command to run in each new worktree, e.g. "uv sync --frozen"; '
        "empty string clears it",
    )
    prov.add_argument(
        "--reuse-venv",
        dest="reuse_venv",
        default=None,
        help="repo-relative path to a virtualenv in the base clone to link into each "
        "worktree, e.g. backend/.venv; empty string clears it",
    )
    prov.add_argument("--clear", action="store_true", help="turn provisioning off for this repo")
    rset = rsub.add_parser(
        "set",
        help="per-repo settings (no flags: show what is configured)",
    )
    rset.add_argument("name", help="registered repository name")
    rset.add_argument(
        "--sparse",
        nargs="*",
        default=None,
        metavar="DIR",
        help=(
            "make the base clone a sparse (cone-mode) checkout of these directories "
            "(bare: root files only); worktrees leased from now on follow it"
        ),
    )
    rset.add_argument(
        "--no-sparse",
        dest="no_sparse",
        action="store_true",
        help="turn sparse checkout off: the base clone and new worktrees get the whole repo",
    )
    rset.add_argument(
        "--migrations-glob",
        dest="migrations_glob",
        default=None,
        help=(
            "where this repo keeps database migrations, so dispatch and review can warn "
            "when two unmerged tasks add one off the same head; default "
            "**/alembic/versions/*.py, empty string restores it"
        ),
    )
    rset.add_argument(
        "--no-ci",
        dest="no_ci",
        nargs="?",
        const="yes",
        default=None,
        metavar="yes|no",
        help=(
            "this repository has no CI, so `mm stack merge` may land a layer with no checks "
            "at all (otherwise no checks means CI has not reported yet); `--no-ci no` clears it"
        ),
    )
    rset.add_argument(
        "--forge-check-seconds",
        dest="forge_check_seconds",
        default=None,
        metavar="SECONDS|default",
        help=(
            "the time budget of the forge check at each turn's end, and of the forge read at "
            "each launch (default 120; 30 to 3600); refs it does not reach are left "
            "unexamined and tried again by the next check; `default` (or an empty string) "
            "goes back to the default"
        ),
    )
    rset.add_argument(
        "--forge-refs",
        dest="forge_refs",
        choices=("all", "own"),
        default=None,
        help=(
            "which other refs of the forge the end-of-turn check judges: all (the default) "
            "or own, only the task's branch and the default branch, for a repository with "
            "so many busy refs that judging every one takes too long; with own, a worker's "
            "push to any other ref is not seen (its git still refuses the push)"
        ),
    )
    rset.add_argument(
        "--db-url-template",
        dest="db_url_template",
        default=None,
        metavar="TEMPLATE",
        help="DATABASE_URL template; placeholders: {port}, {name}, {task_id}; empty clears it",
    )
    rset.add_argument(
        "--test-db-url-template",
        dest="test_db_url_template",
        default=None,
        metavar="TEMPLATE",
        help="TEST_DATABASE_URL template; placeholders: {port}, {name}, {task_id}; empty clears it",
    )
    rset.add_argument(
        "--secret-names",
        dest="secret_names",
        default=None,
        metavar="PATTERNS",
        help=(
            "comma-separated file-name patterns this repository adds to the config's "
            "secret-file list (`!name` exempts one, e.g. `!.npmrc`); the auto-commit holds "
            "such a new file back and an mm push refuses it; empty clears them"
        ),
    )
    rset.add_argument(
        "--source-line-ceiling",
        dest="source_line_ceiling",
        default=None,
        metavar="LINES",
        help="maximum source-file line count enforced by the repo harness; 0 clears it",
    )
    rset.add_argument(
        "--needs-elevated-localhost",
        dest="needs_elevated_localhost",
        action="store_true",
        default=None,
        help="record that localhost and Git object operations may need the elevated path",
    )
    # The environment block every worker dispatched to this repo is handed
    # (issue #60). Each is optional; `no` or an empty string clears it.
    rset.add_argument(
        "--compose-stack",
        dest="compose_stack",
        default=None,
        metavar="YES|NO|FILE",
        help=(
            "this repo runs a per-task database stack with docker compose: `yes` for the "
            "repo's default compose file, or the compose file's repo-relative path; dispatch "
            "then assigns compose_project=task_<n> and a port and puts the override recipe "
            "in the worker's brief; `no` clears it"
        ),
    )
    rset.add_argument(
        "--db-port-base",
        dest="db_port_base",
        default=None,
        metavar="PORT",
        help=(
            "the base a task's database host port is derived from (base + task id), "
            "e.g. 54000; 0 clears it"
        ),
    )
    rset.add_argument(
        "--db-port-variable",
        dest="db_port_variable",
        default=None,
        metavar="NAME",
        help=(
            "the variable name the port travels under in make overrides and the root .env "
            "(default DB_PORT; e.g. APP_DB_PORT); empty string restores the default"
        ),
    )
    rset.add_argument(
        "--push-hook-runs-full-suite",
        dest="push_hook_runs_full_suite",
        default=None,
        metavar="YES|NO",
        help=(
            "this repo's pre-push hook runs the full suite: workers are told to stop at the "
            "code-level gates, commit, and report the head SHA in their done note, and the "
            "harness pushes the lease branch on their behalf"
        ),
    )
    rset.add_argument(
        "--local-gate",
        dest="local_gate",
        default=None,
        metavar="COMMAND",
        help=(
            "the repo's usual local check, offered to workers as a hint their plan may use, "
            'e.g. "make test-backend"; the full suite is CI\'s; empty string clears it'
        ),
    )
    rset.add_argument(
        "--full-suite-owner",
        dest="full_suite_owner",
        default=None,
        metavar="WHO",
        help="who runs the full suite (default ci); empty string restores the default",
    )
    rset.add_argument(
        "--evidence-dir",
        dest="evidence_dir",
        default=None,
        metavar="DIR",
        help=(
            "worktree-relative directory workers write receipts to (default .mm-evidence; "
            "excluded from version control, listed by `mm review show`); must be relative, "
            "inside the worktree, and hold no tracked files; empty string restores it"
        ),
    )
    repo.set_defaults(func=_cmd_repo)

    supervisor = sub.add_parser("supervisor", help="run and control the supervisor")
    ssub = supervisor.add_subparsers(dest="supervisor_cmd", required=True)
    serve = ssub.add_parser("serve", help="run the supervisor (blocking; --detach to daemonize)")
    serve.add_argument(
        "--detach",
        action="store_true",
        help="run in its own session with logs under .mm/run/ (same as `supervisor start`)",
    )
    ssub.add_parser(
        "start",
        help=(
            "start the supervisor detached from this terminal and harness: own session, "
            "pid in .mm/run/supervisor.pid, log in .mm/run/supervisor.log"
        ),
    )
    ssub.add_parser("status", help="ping a running supervisor")
    ssub.add_parser("stop", help="ask a running supervisor to shut down")
    supervisor.set_defaults(func=_cmd_supervisor)

    dispatch = sub.add_parser("dispatch", help="dispatch a task to a registered repo")
    dispatch.add_argument("--repo", required=True, help="registered repository name")
    dispatch.add_argument(
        "--title",
        default=None,
        help=(
            "the objective, in one line; optional when --brief is given, which takes it "
            "from the brief's first Markdown heading. An explicit --title always wins"
        ),
    )
    dispatch.add_argument("--instructions", default=None, help="task instructions")
    dispatch.add_argument(
        "--ends-at",
        choices=["review", "done"],
        default="done",
        help="worker terminal progress phase (default: done)",
    )
    dispatch.add_argument(
        "--time-limit",
        dest="time_limit",
        type=_turn_limit_arg,
        default=None,
        help=(
            "how long each of this task's worker turns may run before the supervisor "
            "stops it (resumable): '6h', '90m', '45s'; 0 or unset is the configured limit "
            "(`mm config health --turn-limit`, default 4h); 'none' for no limit"
        ),
    )
    dispatch.add_argument(
        "--brief",
        default=None,
        help=(
            "read the task instructions from this file; refused if missing or empty, "
            "and archived under .mm/briefs/<repo>/task-<id>.md after dispatch"
        ),
    )
    dispatch.add_argument(
        "--strict",
        action="store_true",
        help=(
            "refuse to dispatch when the brief lint finds anything (by default findings "
            "are printed as warnings and the dispatch goes ahead)"
        ),
    )
    dispatch.add_argument(
        "--provider",
        default=None,
        choices=["fake", "claude", "codex"],
        help="worker provider (default: the configured one); `fake` only when asked for by name",
    )
    dispatch.add_argument(
        "--prior-attempt",
        dest="prior_attempt",
        type=int,
        default=None,
        help=(
            "the ended task this dispatch retries, when its title does not match (a closed, "
            "failed or cancelled task with the same title is found on its own); the brief "
            "then owes a `## Prior attempt` section and the worker's block names how it ended"
        ),
    )
    dispatch.add_argument("--model", default=None, help="worker model (refused above the ceiling)")
    dispatch.add_argument(
        "--reasoning", default=None, help="worker reasoning (refused above the ceiling)"
    )
    dispatch.add_argument(
        "--run-id", dest="run_id", type=int, default=None, help="attach to an existing run"
    )
    dispatch.add_argument(
        "--stack-on",
        dest="stack_on",
        type=int,
        default=None,
        help=(
            "build on this task: the worker starts from that task's lease branch and "
            "the stack parent is recorded, so `mm stack` and `mm deliver` follow the "
            "chain without being told a branch name. The parent need not have pushed "
            "yet: a branch not on the forge is taken from the base clone or the "
            "parent's lease worktree"
        ),
    )
    dispatch.add_argument(
        "--base",
        default=None,
        help=(
            "start the worker from <branch> instead of the repo base (stacked PRs): "
            "the forge's copy when it has one, else the local lease branch; recorded "
            "on the task so `mm deliver` opens the PR against it"
        ),
    )
    dispatch.add_argument(
        "--accept-preflight",
        dest="accept_preflight",
        action="append",
        choices=["remote", "base", "lease", "gate", "overlap", "empty-parent"],
        default=[],
        metavar="CHECK",
        help=(
            "let the dispatch through a failing preflight check: remote, base, lease, gate, "
            "overlap (in-flight work touches the same files) or empty-parent (the stack "
            "parent has no commits yet) (repeatable; there is no blanket skip). Needs "
            "--reason; each is recorded as an event on the task"
        ),
    )
    dispatch.add_argument(
        "--reason",
        default=None,
        help="why a --accept-preflight check is being waved through (recorded on the task)",
    )
    dispatch.set_defaults(func=_cmd_dispatch)

    brief = sub.add_parser("brief", help="check a task brief before dispatching it")
    bsub = brief.add_subparsers(dest="brief_cmd", required=True)
    blint = bsub.add_parser(
        "lint",
        help=(
            "the shape a worker can be right about: Symptom before Hypotheses, a probe per "
            "hypothesis, an Expected discrepancies row per hypothesis, scope rules that do "
            "not contradict the required cases, and no evidence under /tmp. Exit 1 on findings"
        ),
    )
    blint.add_argument("file", help="the brief (Markdown)")
    blint.add_argument(
        "--provider",
        default="claude",
        choices=["claude", "codex"],
        help=(
            "check literal commands against this provider's command surface (default claude: "
            "the worker allowlist; codex has a real shell and skips the check)"
        ),
    )
    blint.add_argument(
        "--prior-attempt",
        dest="prior_attempt",
        default=None,
        help="describe the earlier attempt to require a `## Prior attempt` section",
    )
    blint.add_argument(
        "--ends-at",
        choices=["review", "done"],
        default="done",
        help="terminal phase to check the brief against (default: done)",
    )
    brief.set_defaults(func=_cmd_brief)

    worktree = sub.add_parser("worktree", help="inspect and reclaim leased and orphaned worktrees")
    wtsub = worktree.add_subparsers(dest="worktree_cmd", required=True)
    wtlist = wtsub.add_parser(
        "list",
        help=(
            "slot, task, status, branch, dirty/clean, size — leased slots plus the "
            "pool directories on disk no active lease owns (shown as orphaned)"
        ),
    )
    wtlist.add_argument("--repo", default=None, help="only this registered repo")
    wtlist.add_argument("--json", action="store_true", help="machine-readable output")
    wtprune = wtsub.add_parser(
        "prune",
        help=(
            "remove the worktrees of finished tasks, and the orphaned slots, that "
            "hold nothing unique"
        ),
    )
    wtprune.add_argument("--repo", default=None, help="only this registered repo")
    wtprune.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="report what would go without touching anything",
    )
    worktree.set_defaults(func=_cmd_worktree)

    wait = sub.add_parser(
        "wait",
        help="BLOCKING long-poll until a run is actionable (scripts/tests; "
        "use --timeout 0 for a non-blocking drain). Prefer `mm run` in a live turn.",
    )
    wait.add_argument("run_id", type=int)
    wait.add_argument("--timeout", type=float, default=30.0)
    wait.add_argument(
        "--after-seq",
        dest="after_seq",
        type=int,
        default=0,
        help="only report actionable events with seq greater than this (a cursor)",
    )
    wait.set_defaults(func=_cmd_wait)

    run = sub.add_parser(
        "run", help="non-blocking snapshot of a run (task states, actionable events, usage)"
    )
    run.add_argument("run_id", type=int)
    run.add_argument("--json", action="store_true", help="machine-readable output")
    run.set_defaults(func=_cmd_run)

    task = sub.add_parser("task", help="inspect a task, or close/repair its bookkeeping")
    tksub = task.add_subparsers(dest="task_cmd", required=True)
    tkshow = tksub.add_parser("show", help="non-blocking snapshot of a single task")
    tkshow.add_argument("task_id", type=int)
    tkshow.add_argument("--json", action="store_true", help="machine-readable output")
    tkclose = tksub.add_parser(
        "close", help="end a task that will not be delivered, and give its slot back"
    )
    tkclose.add_argument("task_id", type=int)
    tkclose.add_argument("--reason", required=True, help="why this task is over")
    tkclose.add_argument(
        "--not-the-worker",
        type=int,
        default=None,
        metavar="PID",
        help=_NOT_THE_WORKER_HELP,
    )
    tkpush = tksub.add_parser(
        "push",
        help="push a task's lease worktree onto its own branch (what the harness does itself)",
    )
    tkpush.add_argument("task_id", type=int)
    tkseen = tksub.add_parser(
        "seen-push",
        help="record that you have seen what moved this task's branch outside mm "
        "(status and health name it until then)",
    )
    tkseen.add_argument("task_id", type=int)
    tkset = tksub.add_parser("set-status", help="repair a task's status, with a note")
    tkset.add_argument("task_id", type=int)
    tkset.add_argument("status", choices=list(TASK_STATUSES))
    tkset.add_argument("--note", default=None, help="why the status was corrected")
    tkenv = tksub.add_parser(
        "env",
        help=(
            "small facts attached to a task — set `compose_project=<name>` and the "
            "task's compose stack is torn down when the task ends"
        ),
    )
    tkenvsub = tkenv.add_subparsers(dest="task_env_cmd", required=True)
    tkenvset = tkenvsub.add_parser("set", help="record key=value on a task")
    tkenvset.add_argument("task_id", type=int)
    tkenvset.add_argument(
        "assignments",
        nargs="+",
        metavar="KEY=VALUE",
        help="e.g. compose_project=task_12",
    )
    tkenvshow = tkenvsub.add_parser("show", help="everything recorded on a task")
    tkenvshow.add_argument("task_id", type=int)
    tkenvshow.add_argument("--json", action="store_true", help="machine-readable output")
    task.set_defaults(func=_cmd_task)

    stack = sub.add_parser(
        "stack",
        help="render, merge, or rebuild a native pull-request stack",
    )
    stack.add_argument(
        "command_or_id",
        help="a task/run id to view, or `merge` / `rebuild`",
    )
    stack.add_argument("id", nargs="?", type=int, help="task id for merge/rebuild")
    stack.add_argument(
        "--layer-by-layer",
        action="store_true",
        help="with merge, merge the lowest layer natively and retarget the next instead of "
        "one atomic `gh stack merge` (one CI run per layer; only when there is a reason)",
    )
    stack.add_argument(
        "--all",
        action="store_true",
        help="when merging layer by layer (asked for, or because `gh stack` is missing), "
        "continue upward until the stack is done or a check is red",
    )
    stack.add_argument("--json", action="store_true", help="machine-readable output")
    stack.set_defaults(func=_cmd_stack)

    lease = sub.add_parser("lease", help="worktree lease bookkeeping")
    lsub = lease.add_subparsers(dest="lease_cmd", required=True)
    lrelease = lsub.add_parser("release", help="release a stuck lease and free the slot")
    lrelease.add_argument("task_id", type=int)
    lrelease.add_argument("--reason", default="released by hand", help="why it was released")
    lrelease.add_argument(
        "--remove-branch",
        dest="remove_branch",
        action="store_true",
        help="also delete the lease branch (only when its commits are safe elsewhere)",
    )
    lease.set_defaults(func=_cmd_lease)

    resume = sub.add_parser("resume", help="resume a task's provider session")
    resume.add_argument("task_id", type=int)
    resume.add_argument("--message", default=None, help="answer/steer message")
    resume.add_argument(
        "--verify-seconds",
        dest="verify_seconds",
        type=float,
        default=10.0,
        help=(
            "after the resume, wait up to this long for a live worker process (or a recorded "
            "result) and report it; exit 1 if none appears. 0 skips the check"
        ),
    )
    resume.add_argument(
        "--ends-at",
        choices=["review", "done"],
        default=None,
        help="override and persist the task's terminal phase (default: stored value)",
    )
    resume.add_argument(
        "--force-unreviewed",
        dest="force_unreviewed",
        default=None,
        metavar="REASON",
        help=_FORCE_UNREVIEWED_HELP,
    )
    resume.add_argument(
        "--not-the-worker",
        type=int,
        default=None,
        metavar="PID",
        help=_NOT_THE_WORKER_HELP,
    )
    resume.set_defaults(func=_cmd_resume)

    steer = sub.add_parser("steer", help="steer a task (checkpoint or capability-gated interrupt)")
    steer.add_argument("task_id", type=int)
    steer.add_argument("--message", required=True, help="steer message")
    steer.add_argument(
        "--replace",
        action="store_true",
        help=(
            "when queued for a checkpoint, this message supersedes every message queued "
            "before it (default: queued messages are all delivered together, in order)"
        ),
    )
    steer.add_argument(
        "--force-unreviewed",
        dest="force_unreviewed",
        default=None,
        metavar="REASON",
        help=_FORCE_UNREVIEWED_HELP,
    )
    steer.add_argument(
        "--interrupt",
        action="store_true",
        help=(
            "interrupt the live turn even though the installed CLI isn't the version "
            "its capability record was probed on (needs --reason; recorded)"
        ),
    )
    steer.add_argument("--reason", default=None, help="why interrupting is worth the risk")
    steer.add_argument(
        "--not-the-worker",
        type=int,
        default=None,
        metavar="PID",
        help=_NOT_THE_WORKER_HELP,
    )
    steer.set_defaults(func=_cmd_steer)

    answer = sub.add_parser("answer", help="answer a blocked task and record a durable decision")
    answer.add_argument("task_id", type=int)
    answer.add_argument("--answer", required=True, help="the answer to what the task is blocked on")
    answer.add_argument(
        "--scope",
        default="run",
        choices=["task", "run", "global"],
        help="how widely the decision applies (default: run)",
    )
    answer.add_argument("--rationale", default=None, help="why this answer was chosen")
    answer.add_argument(
        "--not-the-worker", type=int, default=None, metavar="PID", help=_NOT_THE_WORKER_HELP
    )
    answer.set_defaults(func=_cmd_answer)

    review = sub.add_parser("review", help="review a task's work (exact-HEAD gate)")
    rvsub = review.add_subparsers(dest="review_cmd", required=True)
    for name in ("show", "approve", "request-changes", "status"):
        p = rvsub.add_parser(name)
        p.add_argument("task_id", type=int)
        if name in ("approve", "request-changes"):
            p.add_argument("--findings", default=None, help="review notes")
        if name == "approve":
            p.add_argument(
                "--note",
                default=None,
                help=(
                    "what you checked and accepted, in your own words; stored against the "
                    "commit you approved, printed by `mm review status|show`, and quoted "
                    "in the pull request `mm deliver` opens"
                ),
            )
            p.add_argument(
                "--head",
                default=None,
                metavar="SHA",
                help=(
                    "the head you reviewed (from `mm review show`); the approval is "
                    "refused if the task's head has moved since"
                ),
            )
            p.add_argument(
                "--risk",
                action="append",
                default=[],
                metavar="'<axis>=<level>: <why>'",
                help=(
                    "change one of the worker's seven risk ratings after checking it "
                    "(repeatable); recorded as the manager's adjustment, shown on the merge "
                    "card and in the pull request"
                ),
            )
    from middle_manager import plan_review_cli

    plan_review_cli.add_parser(rvsub)
    review.set_defaults(func=_cmd_review)

    deliver = sub.add_parser("deliver", help="push and open a PR (requires approval at head)")
    deliver.add_argument("task_id", type=int)
    deliver.add_argument("--no-push", dest="no_push", action="store_true")
    deliver.add_argument("--no-pr", dest="no_pr", action="store_true")
    deliver.add_argument(
        "--remote",
        default=None,
        help="push target; defaults to the repo's registered forge remote",
    )
    deliver.add_argument("--base", default=None, help="PR base branch")
    deliver.add_argument(
        "--title",
        default=None,
        help="pull request title; defaults to the objective the task was dispatched with",
    )
    deliver.add_argument(
        "--body-file",
        dest="body_file",
        default=None,
        metavar="FILE",
        help=(
            "use this file as the pull request body verbatim, instead of the body "
            "composed from the brief, the worker's reports, and the approval note"
        ),
    )
    deliver.add_argument(
        "--allow-file",
        dest="allow_file",
        action="append",
        default=None,
        metavar="PATH",
        help=(
            "let the content at the head of a file the secret-file gate caught (secret-shaped "
            "name or content, or over the size cap) ride this delivery, or its one content "
            "when the head no longer has it; repeat for several; needs --reason, and the "
            "override is recorded, per content, as an event"
        ),
    )
    deliver.add_argument(
        "--allow-history",
        dest="allow_history",
        action="append",
        default=None,
        metavar="PATH",
        help=(
            "let every content of a caught file that is only in the branch's history (not "
            "the one at the head) ride this delivery; repeat for several; needs --reason"
        ),
    )
    deliver.add_argument(
        "--reason",
        default=None,
        help=(
            "why the --allow-file and --allow-history files belong on the branch; recorded "
            "with the override"
        ),
    )
    deliver.add_argument(
        "--merged",
        default=None,
        metavar="SHA",
        help="record delivery against a commit already merged upstream; pushes nothing",
    )
    deliver.set_defaults(func=_cmd_deliver)

    artifact = sub.add_parser("artifact", help="write a Lavish HTML review artifact")
    artifact.add_argument("run_id", type=int)
    artifact.add_argument("--title", required=True)
    artifact.add_argument("--sections", default=None, help="JSON list of {heading,body,options}")
    artifact.set_defaults(func=_cmd_artifact)

    feedback = sub.add_parser("feedback", help="read a Lavish artifact's feedback sidecar")
    feedback.add_argument("artifact_id", type=int)
    feedback.set_defaults(func=_cmd_feedback)

    memory = sub.add_parser(
        "memory", help="durable memory under .mm/memory (per-instance + per-repo)"
    )
    msub = memory.add_subparsers(dest="memory_cmd", required=True)
    msub.add_parser("init", help="scaffold instance memory + seed a dir per registered repo")
    mpath = msub.add_parser("path", help="print the memory dir, or a repo's memory dir")
    mpath.add_argument("--repo", default=None, help="print this repo's memory directory")
    mshow = msub.add_parser("show", help="print the instance memory files, or a repo's memory")
    mshow.add_argument("--repo", default=None, help="show this repo's notes + tasks instead")
    march = msub.add_parser(
        "archive",
        help="retired, superseded and promoted notes and learnings, newest first; "
        "never loaded into any session",
    )
    march.add_argument("--search", default=None, help="only items whose text contains this")
    march.add_argument("--limit", type=int, default=50)
    march.add_argument("--json", action="store_true")
    memory.set_defaults(func=_cmd_memory)
    from middle_manager import memory_cli

    memory_cli.add_parsers(msub)

    note = sub.add_parser(
        "note",
        help="notes for the work under way; each retires itself when its work ends",
    )
    nsub = note.add_subparsers(dest="note_cmd", required=True)
    nadd = nsub.add_parser(
        "add",
        help="record a note with its retire condition (every note also expires after "
        "14 days unless renewed)",
    )
    nadd.add_argument("text")
    nadd.add_argument(
        "--until",
        required=True,
        help="date:YYYY-MM-DD | task:ID | run:ID | plan:KEY | pr:URL | once | manual",
    )
    nadd.add_argument(
        "--scope", default="installation", help="installation | repo:NAME | workflow:NAME"
    )
    nlist = nsub.add_parser("list", help="active notes (all of them with --all)")
    nlist.add_argument("--all", action="store_true")
    nlist.add_argument("--json", action="store_true")
    nretire = nsub.add_parser("retire", help="retire a note by hand; it goes to the archive")
    nretire.add_argument("id", type=int)
    nretire.add_argument("--reason", default=None)
    nrenew = nsub.add_parser(
        "renew", help="keep a note: reset its expiry, and bring it back if it expired"
    )
    nrenew.add_argument("id", type=int)
    nrenew.add_argument("--until", default=None, help="a new retire condition")
    note.set_defaults(func=_cmd_note)

    learn = sub.add_parser(
        "learn",
        help="learnings: how to work from now on, from the user's corrections and from "
        "problems you solved; they hold until replaced, retired or promoted",
    )
    lsub = learn.add_subparsers(dest="learn_cmd", required=True)
    ladd = lsub.add_parser(
        "add",
        help="record a learning. Installation learnings load at session start; repo:NAME "
        "learnings load into every worker on that repository; workflow:NAME learnings do "
        "not load automatically yet (`mm learn list --scope workflow:NAME` shows them)",
    )
    ladd.add_argument("text")
    ladd.add_argument("--scope", required=True, help="installation | repo:NAME | workflow:NAME")
    ladd.add_argument(
        "--source",
        required=True,
        choices=["correction", "problem"],
        help="correction: the user corrected you (needs --quote, or --evidence naming where it "
        "was recorded when their words were not kept); problem: you solved or uncovered one "
        "(needs --evidence)",
    )
    ladd.add_argument("--why", required=True, help="what happened that this follows from")
    ladd.add_argument("--quote", default=None, help="the user's own words, for a correction")
    ladd.add_argument(
        "--evidence",
        action="append",
        default=[],
        help="a task, pull request, commit or command that shows it (repeatable)",
    )
    ladd.add_argument(
        "--replaces", type=int, default=None, help="the learning this one changes; it stops loading"
    )
    llist = lsub.add_parser(
        "list", help="active learnings, optionally for one scope (all of them with --all)"
    )
    llist.add_argument("--scope", default=None, help="installation | repo:NAME | workflow:NAME")
    llist.add_argument("--all", action="store_true")
    llist.add_argument("--json", action="store_true")
    lretire = lsub.add_parser("retire", help="retire a learning; it goes to the archive")
    lretire.add_argument("id", type=int)
    lretire.add_argument("--reason", required=True)
    lpromote = lsub.add_parser(
        "promote",
        help="the runtime now carries this learning for everyone; it stops loading here",
    )
    lpromote.add_argument("id", type=int)
    lpromote.add_argument("--ref", required=True, help="the issue or pull request URL")
    learn.set_defaults(func=_cmd_learn)

    todo = sub.add_parser("todo", help="the manager's intent ledger: next steps and waits")
    tsub = todo.add_subparsers(dest="todo_cmd", required=True)
    tadd = tsub.add_parser("add", help="record a next step")
    tadd.add_argument("text")
    tadd.add_argument("--run", dest="run_id", type=int, default=None)
    tadd.add_argument("--task", dest="task_id", type=int, default=None)
    tadd.add_argument(
        "--blocked-on",
        dest="blocked_on",
        default=None,
        help="user[:what] | review | task:<id> | access[:what]",
    )
    tdone = tsub.add_parser("done", help="mark todo(s) done")
    tdone.add_argument("ids", type=int, nargs="+")
    tdrop = tsub.add_parser("drop", help="drop todo(s) without doing them")
    tdrop.add_argument("ids", type=int, nargs="+")
    treopen = tsub.add_parser("reopen", help="reopen a done/dropped todo")
    treopen.add_argument("id", type=int)
    tblock = tsub.add_parser("block", help="mark a todo as waiting on someone/something")
    tblock.add_argument("id", type=int)
    tblock.add_argument("--on", required=True, help="user[:what] | review | task:<id> | access")
    tunblock = tsub.add_parser("unblock", help="clear a todo's wait")
    tunblock.add_argument("id", type=int)
    tedit = tsub.add_parser("edit", help="rewrite a todo's text")
    tedit.add_argument("id", type=int)
    tedit.add_argument("text")
    tlist = tsub.add_parser("list", help="list open todos (or all)")
    tlist.add_argument("--all", action="store_true")
    tlist.add_argument("--run", dest="run_id", type=int, default=None)
    tlist.add_argument("--json", action="store_true")
    todo.set_defaults(func=_cmd_todo)

    from middle_manager import deck_cli, report_cli

    deck_cli.add_parsers(sub)
    report_cli.add_parser(sub)

    from middle_manager.command_center import cli as command_center_cli

    command_center_cli.add_parsers(sub)

    board_cmd = sub.add_parser("board", help="render the work board from ledger + live state")
    board_cmd.add_argument("--write", action="store_true", help="also refresh .mm/memory/tasks.md")
    board_cmd.set_defaults(func=_cmd_board)

    prog = sub.add_parser(
        "progress", help="worker progress report (record with --phase; inspect without)"
    )
    prog.add_argument("task_id", type=int)
    prog.add_argument("--phase", choices=["plan", "implement", "test", "review", "blocked", "done"])
    prog.add_argument("--note", default="")
    prog.add_argument("--history", action="store_true", help="show every report, oldest last")
    prog.add_argument("--json", action="store_true")
    prog.set_defaults(func=_cmd_progress)

    receipt = sub.add_parser("receipt", help="run a command and retain task evidence")
    receipt.add_argument("task_id", type=int)
    receipt.add_argument("command", nargs=argparse.REMAINDER, help="command to run after --")
    receipt.set_defaults(func=_cmd_receipt)

    refl = sub.add_parser(
        "reflect",
        help="worker reflection: --self (own assessment) and/or --manager (assessment of the "
        "manager); without either, show the task's reflections",
    )
    refl.add_argument("task_id", type=int)
    refl.add_argument(
        "--self", dest="self_note", default=None, help="what you learned, what went well or badly"
    )
    refl.add_argument(
        "--manager",
        dest="manager_note",
        default=None,
        help="how the brief, scope, steering, and review served you",
    )
    refl.add_argument("--json", action="store_true")
    refl.set_defaults(func=_cmd_reflect)

    handoff = sub.add_parser(
        "handoff",
        help="write the snapshot to .mm/memory/handoff.md and print a short pickup prompt",
    )
    handoff.add_argument("--json", action="store_true", help="machine-readable output")
    handoff.add_argument(
        "--session",
        default=None,
        help="also write this manager session's pickup file (.mm/sessions/<id>/pickup.md), "
        "the one the compaction hooks resume from; the low-context notice names the id",
    )
    handoff.set_defaults(func=_cmd_handoff)

    ctx = sub.add_parser(
        "context", help="how much of the manager session's context is left, and the pause marker"
    )
    ctxsub = ctx.add_subparsers(dest="context_cmd", required=True)
    ctxsub.add_parser(
        "record", help="record the status line's context figure (status line JSON on stdin)"
    )
    ctxsub.add_parser(
        "statusline",
        help="mm's own status line: record the figure and print a short line (stdin as above)",
    )
    for name, text in (
        ("show", "print the last figure, its source and age, the stage said and the pickup"),
        ("pause", "record that the pause notice went out to peer sessions"),
        ("unpause", "clear the pause marker (the compaction did not come)"),
    ):
        p = ctxsub.add_parser(name, help=text)
        p.add_argument(
            "--session", default=None, help="session id (default: the most recently recorded)"
        )
        if name == "show":
            p.add_argument("--json", action="store_true", help="machine-readable output")
    ctx.set_defaults(func=_cmd_context)

    watch_cmd = sub.add_parser(
        "watch",
        help=(
            "team heartbeat: print one line of state (in-flight workers, tasks waiting "
            "on you, the pull requests delivered work sits in with their CI verdict, "
            "new events) now and every --interval seconds; relay each tick"
        ),
    )
    watch_cmd.add_argument(
        "--interval",
        type=float,
        default=300.0,
        help="seconds between ticks (default 300 — the 5-minute check-in)",
    )
    watch_cmd.add_argument("--once", action="store_true", help="print one tick and exit")
    watch_cmd.add_argument("--json", action="store_true", help="machine-readable ticks")
    watch_cmd.add_argument(
        "--exit-when-idle",
        dest="exit_when_idle",
        action="store_true",
        help=(
            "for scripts: exit on the second idle tick instead of going quiet and "
            "waiting for the team to have news again, unless a worker is in flight or "
            "a duty only a tick moves stands (a merge to record, or a pull request "
            "with its checks running, say)"
        ),
    )
    watch_cmd.add_argument(
        "--detach",
        action="store_true",
        help=(
            "run in its own session, detached from this terminal and harness, ticks appended "
            "to .mm/run/watch.log (the harness reclaims a tracked background task first)"
        ),
    )
    watch_cmd.add_argument("--stop", action="store_true", help="stop a detached watch")
    watch_cmd.add_argument(
        "--follow",
        action="store_true",
        help=(
            "the listener to arm in your harness: start the detached watch if none is "
            "running, then print each new tick from its log as it lands, so a tick wakes you"
        ),
    )
    watch_cmd.add_argument(
        "--pid",
        type=int,
        default=None,
        metavar="PID",
        help=(
            "with --stop: stop the heartbeat from older code that run/watch.pid names and "
            "clear the file, only if `ps` shows its command line is a Middle Manager watch; "
            "anything else is not signalled and the file is kept"
        ),
    )
    watch_cmd.add_argument(
        "--not-the-watch",
        type=int,
        default=None,
        metavar="PID",
        help=(
            "with --stop: you checked that the pid run/watch.pid names is not a heartbeat; "
            "clear the file and signal nothing"
        ),
    )
    watch_cmd.add_argument(
        "--not-the-listener",
        type=int,
        default=None,
        metavar="PID",
        help=(
            "with --follow: you checked that the pid run/watch-follow.pid names is not a "
            "listener; clear the file and arm this one"
        ),
    )
    watch_cmd.set_defaults(func=_cmd_watch)

    watermark = sub.add_parser(
        "watermark",
        help=(
            "the newest comment timestamp you have processed per external record (ticket "
            "URL or id), so a sweep asks only for what is newer"
        ),
    )
    wmsub = watermark.add_subparsers(dest="watermark_cmd", required=True)
    wmset = wmsub.add_parser("set", help="record the newest processed timestamp for a record")
    wmset.add_argument("key", help="the record: a ticket URL or id, free-form")
    wmset.add_argument("timestamp", help="ISO-8601, e.g. 2026-09-06T14:03:00Z; stored as UTC")
    wmset.add_argument("--note", default=None, help="what the sweep did with it, optional")
    wmget = wmsub.add_parser(
        "get", aliases=["show"], help="print the watermark (exit 1 and say so when unset)"
    )
    wmget.add_argument("key")
    wmget.add_argument("--json", action="store_true", help="the whole row")
    wmclear = wmsub.add_parser("clear", help="forget a record's watermark; the next sweep re-reads")
    wmclear.add_argument("key")
    wmlist = wmsub.add_parser("list", help="every watermark, by key")
    wmlist.add_argument("--json", action="store_true", help="machine-readable output")
    watermark.set_defaults(func=_cmd_watermark)

    health_cmd = sub.add_parser("health", help="are in-flight workers alive and talking?")
    health_cmd.add_argument(
        "--quiet-minutes",
        dest="quiet_minutes",
        type=int,
        default=None,
        help="override the configured silence threshold for this check",
    )
    health_cmd.add_argument("--json", action="store_true", help="machine-readable output")
    health_cmd.set_defaults(func=_cmd_health)

    hook = sub.add_parser("hook", help="ingest a provider lifecycle hook (payload on stdin)")
    hook.add_argument("event", help="lifecycle event name (e.g. stop, session-start)")
    hook.set_defaults(func=_cmd_hook)

    assessment = sub.add_parser(
        "assessment", help="inspect and record proactive manager performance reviews"
    )
    asub = assessment.add_subparsers(dest="assessment_cmd", required=True)
    atick = asub.add_parser("tick", help="prepare a cycle if policy says one is due")
    atick.add_argument("--force", action="store_true", help="prepare a cycle regardless of cadence")
    atick.add_argument("--json", action="store_true")
    astatus = asub.add_parser("status", help="show the latest cycle")
    astatus.add_argument("--json", action="store_true")
    ashow = asub.add_parser("show", help="show the assessment prompt or state")
    ashow.add_argument("id", type=int, nargs="?", default=None)
    ashow.add_argument("--json", action="store_true")
    acomplete = asub.add_parser("complete", help="record findings and proposed experiments")
    acomplete.add_argument("id", type=int)
    acomplete.add_argument("--summary", required=True)
    acomplete.add_argument("--strength", action="append", default=[])
    acomplete.add_argument("--weakness", action="append", default=[])
    acomplete.add_argument(
        "--action-json",
        default=None,
        help=(
            "JSON actions with description/category/observation/likely_cause/"
            "baseline/target/measurement"
        ),
    )
    aalign = asub.add_parser("align", help="record the user's decision on the plan")
    aalign.add_argument("id", type=int)
    aalign.add_argument("--decision", choices=["approved", "revised", "dismissed"], required=True)
    aalign.add_argument("--notes", default=None)
    assessment.set_defaults(func=_cmd_assessment)

    from middle_manager import plan_cli

    plan_cli.add_parser(sub)

    decision = sub.add_parser("decision", help="inspect and manage durable decisions")
    dsub = decision.add_subparsers(dest="decision_cmd", required=True)
    dlist = dsub.add_parser("list", help="list decisions")
    dlist.add_argument("--all", action="store_true", help="include superseded/invalidated")
    dinval = dsub.add_parser("invalidate", help="mark a decision no longer valid")
    dinval.add_argument("id", type=int)
    dforget = dsub.add_parser("forget", help="hard-delete a decision")
    dforget.add_argument("id", type=int)
    decision.set_defaults(func=_cmd_decision)

    usage = sub.add_parser("usage", help="report model usage for a run")
    usage.add_argument("run_id", type=int)
    usage.set_defaults(func=_cmd_usage)

    reconcile = sub.add_parser("reconcile", help="recover half-alive runners")
    reconcile.set_defaults(func=_cmd_reconcile)

    status = sub.add_parser("status", help="show a compact runtime summary")
    status.add_argument(
        "--needs-me",
        dest="needs_me",
        action="store_true",
        help="list every task waiting on you, oldest wait first, however long it has waited",
    )
    status.set_defaults(func=_cmd_status)

    for name in ("start", "manager"):
        start = sub.add_parser(
            name,
            help="talk to the manager: launch the harness and let it drive mm for you",
        )
        start.add_argument(
            "objective",
            nargs="?",
            default=None,
            help="optional objective to hand the manager as the first message",
        )
        start.add_argument(
            "--provider",
            default=None,
            choices=["claude", "codex"],
            help="enter as this harness (default: configured manager provider)",
        )
        start.add_argument("--model", default=None, help="override the manager model")
        start.add_argument("--reasoning", default=None, help="override the manager reasoning")
        start.add_argument(
            "--dry-run",
            dest="dry_run",
            action="store_true",
            help="print the harness invocation instead of launching it",
        )
        start.set_defaults(func=_cmd_start)

    return parser


def _normalize_argv(argv: list[str]) -> list[str]:
    """Keep ``mm task <id>`` and ``mm plan <run_id>`` working now that both have subcommands."""
    if len(argv) >= 2 and argv[0] == "task" and argv[1].isdigit():
        return [argv[0], "show", *argv[1:]]
    if len(argv) >= 2 and argv[0] == "plan" and argv[1].isdigit():
        return [argv[0], "rollout", *argv[1:]]
    return argv


def _has_pull_request(conn, task) -> bool:
    """Whether a delivery of this task opened (or found) a pull request."""
    row = conn.execute(
        "SELECT payload FROM events WHERE task_id = ? AND kind = 'delivered' "
        "ORDER BY id DESC LIMIT 1",
        (task["id"],),
    ).fetchone()
    try:
        payload = json.loads(row["payload"] or "{}") if row is not None else {}
    except ValueError:
        return False
    return bool(payload.get("pr_url") or payload.get("pr_exists"))


def _base_outside_below(conn, task) -> str | None:
    """Why this approval's range would leave a commit below it unreviewed, or None.

    Said at approve time so it is heard early; `mm stack merge` refuses it anyway.
    Only a definite answer refuses here: with no reviewed head below yet, or a
    forge that can't be read, the merge decides.
    """
    from middle_manager import gh_stack, stack_merge
    from middle_manager.review import ReviewError, _recorded_base
    from middle_manager.state import store

    try:
        base = _recorded_base(conn, task)
    except ReviewError:
        return None  # the approval itself says so
    lower_id = task["stacked_on_task"]
    lower = store.get_task(conn, int(lower_id)) if lower_id else None
    below = None
    if lower is not None and not (lower["merged_sha"] or lower["merged_at"]):
        below, _event, _why = stack_merge._approved_head(conn, int(lower_id))
        if below is None:
            return None
    try:
        ctx = gh_stack.repo_context(conn, task)
    except Exception:  # noqa: BLE001 - no context, no early word; the merge checks
        return None
    inside, why = stack_merge.base_below(
        conn, task, below, cwd=ctx.cwd, default_branch=ctx.base, base=base
    )
    return why if inside is False else None


def _worktree_gone(task) -> str | None:
    """Why there is no worktree to approve from, or ``None`` when there is one."""
    if task is None:
        return None
    from middle_manager.stack_merge import worktree_gone

    return worktree_gone(task)


def _forge_elsewhere(conn, task, approved: str) -> str | None:
    """One line when the pull request on the forge is at another commit than the approval."""
    if task is None or not _has_pull_request(conn, task):
        return None
    from middle_manager.stack_merge import forge_head

    on_forge = forge_head(conn, task)
    if not on_forge or on_forge == approved.lower():
        return None
    return (
        f"note: the pull request on the forge is at {on_forge[:12]}, not the approved "
        f"{approved[:12]}; `mm stack merge` will refuse until that commit is pulled into "
        "the worktree and reviewed"
    )


def _record_merge_authority(allow: bool, quote: str) -> int:
    """Record the user's merge-authority decision, superseding the live one."""
    from middle_manager import decisions
    from middle_manager.state import init_db

    conn = init_db()
    try:
        live = decisions.merge_authority(conn)
        decision_id = decisions.record_decision(
            conn,
            question=decisions.MERGE_AUTHORITY_QUESTION,
            answer="yes" if allow else "no",
            scope="global",
            rationale=quote or None,
        )
        if live is not None:
            decisions.supersede(conn, int(live["id"]), decision_id)
        return decision_id
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    from middle_manager import worker_process

    argv = _normalize_argv(list(argv if argv is not None else sys.argv[1:]))
    if worker_process.is_worker() and argv and argv[0] in worker_process.SILENT_COMMANDS:
        return 0
    refused = worker_process.command_refusal(argv)
    if refused:
        print(refused, file=sys.stderr)
        return 2
    parser = build_parser()
    args = parser.parse_args(argv)
    refused = worker_process.task_refusal(getattr(args, "task_id", None))
    if refused and argv[0] in worker_process.WORKER_COMMANDS:
        print(refused, file=sys.stderr)
        return 2
    _check_in(argv)
    return args.func(args)


def _check_in(argv: list[str]) -> None:
    """A manager-side command is the manager checking in; the Command Center shows when."""
    from middle_manager import worker_process
    from middle_manager.command_center import wake

    if worker_process.is_worker() or not wake.is_checkin(argv):
        return
    with contextlib.suppress(Exception):  # bookkeeping must never stop the command itself
        wake.touch_manager()


if __name__ == "__main__":
    raise SystemExit(main())
