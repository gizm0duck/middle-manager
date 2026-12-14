"""`mm doctor` — read-only diagnostics of the environment and config."""

from __future__ import annotations

import json
import re

from middle_manager.config import ConfigError, config_warnings, load_config
from middle_manager.paths import config_path, db_path, mm_home
from middle_manager.providers.capability import LOCAL, record_source, recorded_version
from middle_manager.providers.capability import remedy as capability_remedy
from middle_manager.setup.discovery import discover, usable_harnesses

_SEMVER = re.compile(r"\d+\.\d+\.\d+")


def _installed_version(version_str: str | None) -> str | None:
    if not version_str:
        return None
    m = _SEMVER.search(version_str)
    return m.group(0) if m else None


#: The first git that honours ``GIT_NO_LAZY_FETCH`` (git(1); release notes 2.45.0).
LAZY_FETCH_OFF_SINCE = (2, 45, 0)


def git_lazy_fetch_note(version_str: str | None) -> str | None:
    """A line for a git too old to switch lazy fetching off; None otherwise or unknown."""
    found = _SEMVER.search(version_str or "")
    if not found:
        return None
    version = tuple(int(part) for part in found.group(0).split("."))
    if version >= LAZY_FETCH_OFF_SINCE:
        return None
    since = ".".join(str(part) for part in LAZY_FETCH_OFF_SINCE)
    return (
        f"git older than {since} ignores GIT_NO_LAZY_FETCH: in a partial (blob-less) clone "
        "the forge check then fetches each missing object on its own, slower, though "
        "still inside its time budget"
    )


def _capability_drift(report: dict) -> list[dict]:
    """Compare each provider's recorded probe version with the installed CLI.

    A mismatch means the capability record no longer applies and the provider
    should be re-probed (`python -m middle_manager.probes run`) before trusting
    interrupt/resume steering. ``source`` names which record answered so the
    reader knows whether a local probe or the tracked file is in play.
    """
    out: list[dict] = []
    for h in report["harnesses"]:
        provider = h["name"]
        recorded = recorded_version(provider)
        if recorded is None:
            continue
        installed = _installed_version(h.get("version"))
        drift = installed is not None and installed != recorded
        out.append(
            {
                "provider": provider,
                "recorded": recorded,
                "installed": installed,
                "drift": drift,
                "source": record_source(provider),
            }
        )
    return out


def _schema_status() -> dict:
    from middle_manager.state.db import SCHEMA_VERSION

    status: dict = {
        "path": str(db_path()),
        "present": db_path().exists(),
        "expected": SCHEMA_VERSION,
    }
    if db_path().exists():
        try:
            from middle_manager.state import init_db
            from middle_manager.state.db import schema_version

            conn = init_db()
            status["version"] = schema_version(conn)
        except Exception as exc:  # noqa: BLE001 - diagnostics must not crash
            status["error"] = str(exc)
    return status


def _repo_forges() -> list[dict]:
    """Every registered repo and whether delivery has somewhere to open a PR.

    A repo registered from a local path before forge URLs existed has none: the
    worker pushes, and ``mm deliver`` has no forge to open the pull request
    against — which is exactly the hand-push that cost a delivery on 2026-09-04.
    """
    try:
        from middle_manager.repos import list_repos

        return [
            {
                "name": r["name"],
                "forge_url": r.get("forge_url"),
                "origin": r.get("origin"),
                "stale_heads": _stale_heads(r),
                "evidence_dir_problem": _evidence_dir_problem(r),
                "secret_names_off": _secret_names_off(r),
            }
            for r in list_repos()
        ]
    except Exception:  # noqa: BLE001 - diagnostics must not crash
        return []


def _evidence_dir_problem(repo: dict) -> str | None:
    """Why the stored ``--evidence-dir`` is not used, if it is not.

    A value stored before ``mm repo set`` checked it (or a directory the repository
    has since started tracking) reads as the default, so nothing is lost; this
    line is how the user learns to fix it.
    """
    from middle_manager import environment

    value = repo.get("evidence_dir")
    if not value:
        return None
    path = repo.get("local_path")
    return environment.evidence_dir_problem(value, checkout=path if path else None)


def _secret_names_off(repo: dict) -> bool:
    """Whether the config and the repository's own names switched the name check off.

    That is the manager's call to make (``--secret-names '!*'``, or an empty list in
    the config); doctor says so, because the gate then catches only private-key
    content and size.
    """
    from middle_manager import file_gate

    return file_gate.name_gate_off(file_gate.rules_for(repo))


def _stale_heads(repo: dict) -> dict:
    """Remote HEADs in a base clone that name a branch other than the recorded default.

    Read locally, never from the network. ``gh stack link`` without ``--base`` reads
    ``origin/HEAD``; on 2026-09-23 it named a stale feature branch.
    """
    from middle_manager.repos import FORGE_REMOTE, remote_head

    default = repo.get("default_branch")
    path = repo.get("local_path")
    if not default or not path:
        return {}
    stale = {}
    for remote in ("origin", FORGE_REMOTE):
        head = remote_head(path, remote)
        if head and head != default:
            stale[remote] = head
    return stale


def _context_handoff() -> dict:
    """The low-context handoff's wiring: hooks, the status line's record, thresholds."""
    from dataclasses import asdict

    from middle_manager import context_window
    from middle_manager.config import context_policy
    from middle_manager.setup import harness_hooks, statusline

    out: dict = {}
    try:
        policy = context_policy()
        out["save_at"], out["pause_at"] = policy.save_at, policy.pause_at
        out["hooks"] = harness_hooks.status()
        state = statusline.inspect()
        out["statusline"] = {**asdict(state), "recording": state.recording}
        latest = context_window.latest_session()
        out["latest"] = context_window.describe(latest) if latest else None
    except Exception as exc:  # noqa: BLE001 - diagnostics must not crash
        out["error"] = str(exc)
    return out


def _shipped_routines() -> dict:
    """How many shipped routines this home was offered, and which never were. Read-only."""
    try:
        from middle_manager.command_center import routine_templates

        names = [t.name for t in routine_templates.shipped()]
        offered = routine_templates.ledger()
    except Exception as exc:  # noqa: BLE001 - doctor reports; it never fails on this check
        return {"error": str(exc).replace("\n", " ") or type(exc).__name__}
    return {"shipped": names, "never_offered": [n for n in names if n not in offered]}


def render_shipped_routines(info: dict) -> str | None:
    """The doctor's one line on the routines Middle Manager ships, or None when it ships none."""
    if info.get("error"):
        return f"Shipped routines: could not check them: {info['error']}"
    names, never = info.get("shipped") or [], info.get("never_offered") or []
    if not names:
        return None
    line = f"Shipped routines: this home was offered {len(names) - len(never)} of {len(names)}"
    if never:
        them = "it" if len(never) == 1 else "them"
        line += (
            f"; never offered: {', '.join(never)} "
            f"(`mm routine install {' '.join(never)}` adds {them})"
        )
    return line


def collect() -> dict:
    report = discover()
    home = mm_home()
    cfg_status: dict = {"path": str(config_path()), "present": config_path().exists()}
    if config_path().exists():
        try:
            cfg = load_config()
            cfg_status["valid"] = True
            cfg_status["manager"] = f"{cfg.manager.provider}/{cfg.manager.model}"
            cfg_status["worker_ceiling"] = f"{cfg.worker.provider}/{cfg.worker.max_model}"
            cfg_status["forge"] = cfg.forge.kind
        except ConfigError as exc:
            cfg_status["valid"] = False
            cfg_status["error"] = str(exc)
        cfg_status["unknown_keys"] = config_warnings()
    data = {
        "mm_home": str(home),
        "config": cfg_status,
        "state_db": _schema_status(),
        "environment": report,
        "usable_harnesses": usable_harnesses(report),
        "capability_drift": _capability_drift(report),
        "repos": _repo_forges(),
        **_supervisor_checks(),
        "heartbeat": _heartbeat(),
        "context_handoff": _context_handoff(),
        "unusable_slots": _unusable_slots(),
        "worker_push_guard": _worker_push_guard(),
        "shipped_routines": _shipped_routines(),
    }
    if cfg_status.get("forge") == "bitbucket":
        from middle_manager import forge

        data["bitbucket"] = forge.doctor_status()
    return data


def _worker_push_guard() -> dict:
    """Does a worker's git refuse a push? (see ``worker_push.guard_status``)"""
    try:
        from middle_manager import worker_push

        return worker_push.guard_status()
    except Exception as exc:  # noqa: BLE001 - doctor reports; it never fails on this check
        return {
            "in_force": False,
            "config_written": False,
            "config_dir": "",
            "helper": "",
            "helper_found": False,
            "problem": f"the check itself failed: {exc}",
            "tasks_not_in_force": [],
            "system_rewrites": [],
        }


def _unusable_slots() -> list[dict]:
    """Worktree slots no lease will hand out (see ``health.unusable_slots``)."""
    try:
        from middle_manager import health

        return health.unusable_slots()
    except Exception:  # noqa: BLE001 - doctor reports; it never fails on this check
        return []


def _heartbeat() -> str | None:
    """Is the heartbeat running and ticking (see ``watch.heartbeat_line``)? One line.

    Not a failed check: with nothing owed a tick (``watch.ticks_owed``) its absence
    is said plainly; with work waiting on its ticks, the line says so loudly.
    """
    try:
        from middle_manager import watch
        from middle_manager.state import init_db

        if not db_path().exists():  # no state yet, so no work waits: nothing is created
            return watch.heartbeat_line(owed=watch.Owed())
        return watch.heartbeat_report(init_db())
    except Exception:  # noqa: BLE001 - doctor reports; it never fails on this check
        return None


def _supervisor_checks() -> dict:
    """Is a supervisor running, and does it serve this code? From one ping.

    ``supervisor_not_running`` is the first-line sentence when none answers (a failed
    check: nothing launches, resumes or records a turn without one);
    ``supervisor_outdated`` the restart sentence when it serves other code.
    """
    try:
        from middle_manager.supervisor import version

        ping, down = version.probe()
        outdated = version.mismatch(ping) if ping is not None else None
    except Exception:  # noqa: BLE001 - doctor reports; it never fails on this check
        down, outdated = None, None
    return {"supervisor_not_running": down, "supervisor_outdated": outdated}


def failed(data: dict) -> bool:
    """Does the report hold a failed check that makes `mm doctor` exit non-zero?"""
    return bool(data.get("supervisor_not_running"))


def render_text(data: dict) -> str:
    lines: list[str] = []
    first = data.get("supervisor_not_running") or data.get("supervisor_outdated")
    if first:
        lines.append(first)
    lines.append(f"mm home:   {data['mm_home']}")
    down = data.get("supervisor_not_running")
    if down and "did not answer" in down:
        # It holds its socket and is busy or hung: `mm supervisor start` is refused.
        lines.append("supervisor: [FAILED] did not answer — `mm supervisor status` checks it again")
    elif down:
        lines.append("supervisor: [FAILED] not running — `mm supervisor start`")
    elif "supervisor_not_running" in data:
        lines.append("supervisor: [ok] answering")
    if data.get("heartbeat"):
        lines.append(data["heartbeat"])
    cfg = data["config"]
    if cfg["present"]:
        state = "valid" if cfg.get("valid") else f"INVALID ({cfg.get('error')})"
        extra = ""
        if cfg.get("valid"):
            extra = f" — manager {cfg['manager']}, worker ceiling {cfg['worker_ceiling']}"
        lines.append(f"config:    {cfg['path']} [{state}]{extra}")
        if cfg.get("unknown_keys"):
            lines.append(
                "           skipped settings this version does not know: "
                + ", ".join(cfg["unknown_keys"])
                + " (left over from an older version, or a typo; `mm config` rewrites "
                "the file without them)"
            )
    else:
        lines.append(f"config:    {cfg['path']} [missing — run `mm setup`]")
    lines.append("")
    lines.append("Harnesses:")
    for h in data["environment"]["harnesses"]:
        mark = "ready" if h["available"] else "unavailable"
        v = h.get("version") or "?"
        detail = f" — {h['detail']}" if h.get("detail") else ""
        lines.append(f"  {h['name']:<8} [{mark}] {v}{detail}")
    lines.append("")
    lines.append("Requirements:")
    for r in data["environment"]["requirements"]:
        mark = "ok" if r["available"] else "MISSING"
        v = r.get("version") or ""
        detail = f" — {r['detail']}" if not r["available"] and r.get("detail") else ""
        lines.append(f"  {r['name']:<8} [{mark}] {v}{detail}")
        if r["name"] == "git" and r["available"]:
            note = git_lazy_fetch_note(r.get("version"))
            if note:
                lines.append(f"           {note}")
    lines.append("")
    lines.append("Companion tools:")
    for c in data["environment"]["companions"]:
        mark = "present" if c["available"] else "not provisioned"
        lines.append(f"  {c['name']:<12} [{mark}]")
    bitbucket = data.get("bitbucket")
    if bitbucket:
        lines.append("")
        lines.append("Bitbucket (twg):")
        if not bitbucket.get("available"):
            lines.append(f"  twg      [MISSING] — {bitbucket.get('hint')}")
        elif bitbucket.get("bitbucket_ok"):
            lines.append(f"  twg      [ok] {bitbucket.get('path')} — Bitbucket access ready")
        else:
            lines.append(
                f"  twg      [NOT READY] {bitbucket.get('path')} — Bitbucket access is "
                f"{bitbucket.get('bitbucket_status')}; {bitbucket.get('hint')}"
            )
    drift = data.get("capability_drift", [])
    if drift:
        lines.append("")
        lines.append("Provider capability matrix:")
        for d in drift:
            installed = d["installed"] or "?"
            origin = "local probe" if d.get("source") == LOCAL else "tracked record"
            if d["drift"]:
                lines.append(
                    f"  {d['provider']:<8} DRIFT — {origin} says {d['recorded']}, "
                    f"installed {installed}; re-probe with "
                    f"`{capability_remedy(d['provider'])}`"
                )
            else:
                lines.append(f"  {d['provider']:<8} ok — {origin}, probed at {d['recorded']}")
    repos = data.get("repos", [])
    if repos:
        lines.append("")
        lines.append("Registered repositories:")
        for r in repos:
            if r.get("forge_url"):
                lines.append(f"  {r['name']:<24} forge {r['forge_url']}")
            else:
                lines.append(
                    f"  {r['name']:<24} NO FORGE — deliver cannot open pull requests; "
                    "re-register it with `mm repo add <path> --forge-url <url>`"
                )
            problem = r.get("evidence_dir_problem")
            if problem:
                lines.append(
                    f"  {r['name']:<24} {problem}; using .mm-evidence until "
                    f"`mm repo set {r['name']} --evidence-dir <dir>` stores a usable one"
                )
            if r.get("secret_names_off"):
                lines.append(
                    f"  {r['name']:<24} secret-file names are OFF: no .env, key or "
                    "credentials file is held back or refused by its name (private-key "
                    "content and the size cap still are); check `[files] secret_names` and "
                    f"`mm repo set {r['name']} --secret-names`"
                )
            for remote, head in (r.get("stale_heads") or {}).items():
                lines.append(
                    f"  {r['name']:<24} {remote}/HEAD names {head}, not the default branch "
                    f"on record; run `mm repo sync {r['name']}`"
                )
    guard = data.get("worker_push_guard")
    if guard:
        from middle_manager import worker_push

        lines.append("")
        lines.append(worker_push.describe_guard(guard))
    slots = data.get("unusable_slots") or []
    if slots:
        from middle_manager import health

        lines.append("")
        lines.append("Worktree slots that are never leased:")
        for entry in slots:
            lines.append(f"  {health.describe_unusable_slot(entry)}")
    lines.extend(_render_context_handoff(data.get("context_handoff") or {}))
    shipped = render_shipped_routines(data.get("shipped_routines") or {})
    if shipped:
        lines.append("")
        lines.append(shipped)
    db = data["state_db"]
    if db.get("present") and db.get("version") is not None:
        mark = "ok" if db.get("version") == db.get("expected") else "MISMATCH"
        lines.append("")
        lines.append(f"State DB schema: v{db['version']} (expected v{db['expected']}) [{mark}]")
    lines.append("")
    usable = data["usable_harnesses"]
    lines.append(f"Usable harnesses: {', '.join(usable) if usable else 'none'}")
    return "\n".join(lines)


def _render_context_handoff(ctx: dict) -> list[str]:
    lines = ["", "Low-context handoff:"]
    if ctx.get("error"):
        return [*lines, f"  could not check it: {ctx['error']}"]
    lines.append(
        f"  lines    hand off at {ctx.get('save_at')}% of context left, pause at "
        f"{ctx.get('pause_at')}% (`mm config context`)"
    )
    for h in ctx.get("hooks", []):
        if not h["readable"]:
            lines.append(f"  {h['harness']:<8} [UNREADABLE] {h['path']}")
        elif h["missing"]:
            lines.append(
                f"  {h['harness']:<8} [MISSING] {', '.join(h['missing'])} in {h['path']}; "
                "`mm setup` adds them"
            )
        else:
            lines.append(f"  {h['harness']:<8} [ok] hooks: {', '.join(h['wired'])}")
    sl = ctx.get("statusline") or {}
    if sl:
        # For this installation only: another installation's line never counts.
        mark = "recording" if sl.get("recording") else "estimate only"
        lines.append(f"  status   [{mark}] {sl.get('detail')}")
        if sl.get("line"):
            lines.append(f"           {sl['line']}")
    latest = ctx.get("latest")
    if latest:
        from middle_manager.context_window import render_description

        lines.extend(f"  {line}" for line in render_description(latest).splitlines())
    return lines


def run_doctor(as_json: bool = False) -> str:
    return report(as_json=as_json)[0]


def report(as_json: bool = False) -> tuple[str, bool]:
    """The doctor's report, and whether a check in it failed."""
    data = collect()
    text = json.dumps(data, indent=2) if as_json else render_text(data)
    return text, failed(data)
