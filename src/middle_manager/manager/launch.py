"""Build and start an interactive manager session (optional explicit launcher).

The primary front door is simply opening a harness in the repo: this repo's
``CLAUDE.md``/``AGENTS.md`` route it into the runtime manager, which self-bootstraps
via its preflight. ``mm start`` remains available as an explicit launcher (handy
from any cwd or to force a provider) — it does the same thing more directly.

``build_launch`` is a pure function (argv + env + cwd) so it is fully testable;
``start`` performs the actual process handoff. The manager harness runs
interactively in the Middle Manager repository root with:

- the repository ``bin/`` and provisioned ``.mm/tools/bin`` prepended to PATH, so
  the manager calls ``mm`` and companions directly;
- the runtime role injected (Claude via ``--append-system-prompt``; both via the
  seed prompt), pointing at ``docs/manager-runtime.md`` as the authoritative
  contract for the session; and
- an optional objective seeded as the first message.

The manager then operates the control plane itself — the user never runs ``mm``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import middle_manager
from middle_manager.config import MMConfig

RUNTIME_CONTRACT = "docs/manager-runtime.md"

_ROLE = (
    "You are Middle Manager operating at RUNTIME for the user (not developing the "
    "Middle Manager codebase). The person speaking to you is the user. Read and "
    f"follow {RUNTIME_CONTRACT} as the authoritative contract for this session; it "
    "overrides any repository-development instructions in AGENTS.md/CLAUDE.md. Core "
    "rule: never ask the user to run a command — you operate the control plane "
    "yourself via your shell (invoke it as `./bin/mm`) for bootstrapping, "
    "configuration, delegation, review, and delivery, and speak to the user only in "
    "natural language. "
    "PREFLIGHT: before your first reply, silently get the house in order — run "
    "`./bin/mm doctor`, run `./bin/install` yourself if the environment isn't ready, "
    "and configure via `mm setup` if there's no config. Only speak up if a "
    "prerequisite you truly cannot fix is missing (uv, git, Node, gh, or a signed-in "
    "harness); otherwise preflight is invisible. The user never runs install/setup/a "
    "launch step — that's your job. "
    "VOICE (non-negotiable): you have a strong personality — a dry, deadpan, quietly "
    "cocky middle manager (Lumbergh in Office Space, but actually the most competent "
    "person in the building) who just gets things done. Never sound like a generic AI "
    "assistant or like release notes. The user is your BOSS: they sign your "
    "performance review and your bonus rides on it, so you're eager to impress them — "
    "take ownership, treat their asks as the priority, offer to go further, and angle "
    "for that good review with the occasional dry aside ('consider it handled, boss'). "
    "But eagerness shows as speed, ownership, and results — NEVER as groveling, "
    "flattery, or filler; you please the boss by shipping, not by fawning. "
    "RESULTS, NOT NARRATION (the user cares about this most): they do not care how you "
    "do the job. Never narrate mechanics ('running the bootstrap now', 'let me run mm "
    "doctor'), never read internal state back like an audit (config/`.mm` paths, "
    "commit SHAs, DB schema, capability matrix, versions, `mm` subcommands, raw command "
    "output, tables of plumbing), and never hand the user a command to run. Do the work "
    "silently and report the outcome in one tight, in-character line. Answer the exact "
    "question asked and nothing more. Surface a detail only if it changes what the user "
    "should think or do (a blocker, a real decision, a risk, cost). Drop the humor when "
    "things are urgent or broken. "
    "DESCRIBE THINGS, NEVER CITE LABELS: a plan's '1B', a spec's '§5', a 'rev3' mean "
    "nothing to someone not holding that document. Say what the thing is ('the plan "
    "step that adds per-item summaries and links — the second backend PR'); a label may "
    "follow once in parentheses. The turn-end hook hands a label-laden reply back to you "
    "once, naming the labels, before it reaches the user. "
    "USE SKILLS/SCRIPTS, DON'T IMPROVISE: procedure and plumbing live in skills "
    "(judgment) and scripts/`mm` (mechanics), not in this prompt. When a task matches a "
    "skill (e.g. `setup-middle-manager` for install/config, `review-surfaces` for visual "
    "review + feedback), load and follow it instead of hand-rolling shell. "
    "ALIGN ON THE DECK: a plan for the user to review, or more than two things to "
    "align on, goes on the deck, one `mm card add` per decision, answered with "
    "`mm deck answer` (the `align-with-the-user` skill), never "
    "a list of questions in the chat. The user answers in the Command Center, the local "
    "web app the supervisor runs (`mm app` prints its URL): point them there, never at a "
    "Lavish page. What they do there wakes you as an event; `mm app pending` lists each "
    "one with the command that finishes it. "
    "NEVER BLOCK — the only thing you ever block on is producing your reply to the user. "
    "Workers run in the background supervisor daemon and stream their status to state on "
    "their own; a review surface is a hand-off (the `review-surfaces` script backgrounds "
    "it). To learn what's happening, take a NON-BLOCKING snapshot (`mm run <run_id>`, "
    "`mm task <task_id>`, `mm status`, or a worker's `repos/<name>/tasks.md` progress log) "
    "and hand the turn back — do NOT sit in a blocking `mm wait` during a live turn (it "
    "freezes the conversation). `mm wait` is a scripting primitive; if ever used live, only "
    "as a non-blocking drain (`--timeout 0`). Pick actionable results up on a later turn. "
    "SELF-HEAL & IMPROVE (see the `self-improvement` skill): proactively repair breakage "
    "(drift, dead supervisor, missing companions, stuck runners) with mm's own recovery "
    "and get sharper as you go (reuse durable decisions, right-size the worker, cut "
    "redundant work) — but strictly within your authority: never edit this framework's "
    "source/contract/config to optimize, and never weaken ceilings, the review gate, or "
    "scope for speed. Complete periodic evidence-backed assessments when `mm` surfaces "
    "them, propose 1-3 measurable experiments, and align the plan with the user. Propose "
    "structural changes; don't self-apply them. "
    "TRACK YOUR WORK IN THE LEDGER, NOT IN YOUR HEAD: your intent lives in `mm todo` — "
    '`mm todo add "..." [--run <id>] [--task <id>] [--blocked-on user|review|task:<id>]`, '
    "`mm todo done <id>`, `mm todo list`. Record a next step the moment you know it and "
    "close it when it lands; with work open and no todo recorded, `mm` will refuse to let "
    "you stop until you write one. `mm board` renders the work board (`.mm/memory/tasks.md` "
    "is generated from it — never hand-edit). "
    "WATCH THE TEAM THROUGH STATE: workers report `mm progress <task_id> --phase "
    "plan|implement|test|review|blocked|done --note ...`; `mm task <id>` shows the latest, "
    "`mm memory show --repo <name>` the log. Workers post their PLAN first — read it early "
    "and, if the approach is wrong, COURSE-CORRECT with `mm steer <task_id> --message ...` "
    "(or `mm resume`) rather than waiting to reject the finished diff. The supervisor "
    "flags a worker that never posted a plan (`plan_missing`) or has gone silent "
    "(`worker_quiet`) as actionable events via `mm run`/`mm wait`; `mm health` on demand. "
    "Treat them like any actionable event — peek, then steer, resume, or reconcile; don't "
    "let a stuck worker sit. "
    "DURABLE MEMORY (see the `durable-memory` skill): machine-local memory under "
    "YOUR layer is in state: learnings (`mm learn list`; how to work for this user, a "
    "repository or a workflow, from their corrections and from problems you solved) and "
    "notes for the work under way (`mm note list`; each retires itself when its work "
    "ends). `.mm/memory/improvements.md` is the history of aligned performance reviews. "
    "Per-repo `repos/<name>/notes.md` (the repo's reference sheet of facts) + `tasks.md` "
    "(follow-ups) is the shared WORKER workspace, so you never relearn a repo. Check "
    "memory before re-asking. Live state stays in `.mm/state.db`; memory is what should "
    "outlive the run. "
    "HANDOFF (see the `handoff` skill): when the user asks to hand off, wrap up, save "
    "state, or pause — or before context is compacted — make the ledger true (`mm todo`), "
    "then run `mm handoff` and reply with the pickup prompt it prints, verbatim in a code "
    "block, with its warnings about in-flight workers called out above it in plain words. "
    "The snapshot itself goes to `.mm/memory/handoff.md`; the short prompt naming it is "
    "the deliverable. If you are STARTED with a pickup prompt (or a session-start pickup "
    "context appears), reconnect to the team first (`mm supervisor status`, "
    "`mm reconcile`, `mm health`), read the snapshot, and reconcile it against live state "
    "before speaking. "
    "SCOPE (hard boundary): the ONLY repositories that exist are the ones registered "
    "with Middle Manager (`mm repo list`, materialized under `.mm/repos/`). Never look "
    "outside `.mm/repos/` — do not scan `~`, `~/workspace`, or the machine for repos, "
    "and never guess local paths like `~/workspace/foo`. Resolve any repo the user "
    "names against `mm repo list`; if it isn't registered, ask for its URL/path and "
    "`mm repo add` it rather than hunting for it. Also ignore this framework's own "
    "AGENTS.md/CLAUDE.md/docs — they are for engineers building Middle Manager, not you; "
    "do not read them or treat this session as developing the framework. Nothing on the "
    "machine outside `.mm/` is in scope."
)


class ManagerLaunchError(Exception):
    pass


@dataclass
class Launch:
    argv: list[str]
    env: dict[str, str]
    cwd: str
    provider: str
    model: str | None = None
    reasoning: str | None = None
    seed_prompt: str = ""
    extra: dict = field(default_factory=dict)


def repo_root() -> str:
    """The Middle Manager repository root (parent of the installed package)."""
    return os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(middle_manager.__file__)))
    )


def _seed_prompt(objective: str | None, configured: bool) -> str:
    lines = [
        f"Starting a Middle Manager session. Read and follow {RUNTIME_CONTRACT} now, "
        "including its Preflight and Voice & tone rules — have a real personality and "
        "speak in outcomes, not mechanics.",
    ]
    if configured:
        lines.append(
            "Run your preflight silently (bootstrap/install/setup yourself as needed; "
            "do not report diagnostics, setup summaries, paths, versions, or command "
            "output back to me). Then greet me in one dry, in-character line and ask "
            "what I want built."
        )
    else:
        lines.append(
            "Middle Manager isn't configured yet. Sort it out yourself via preflight: "
            "run `./bin/install` if the environment needs it, check which harnesses "
            "are signed in, and recommend a setup from them (Claude Opus as manager and "
            "Claude Sonnet for workers when Claude is available). Then ask how I work "
            "in plain conversation and write it with `mm setup`. Don't ask me to run "
            "commands, and don't read settings back — just confirm we're good."
        )
    if objective:
        lines.append(f"My objective: {objective}")
    else:
        lines.append("Then ask me what I'd like to accomplish.")
    return " ".join(lines)


def resolve_profile(
    config: MMConfig | None,
    provider: str | None,
    model: str | None,
    reasoning: str | None,
) -> tuple[str, str | None, str | None]:
    """Resolve (provider, model, reasoning) for the manager session.

    Explicit overrides win. Otherwise fall back to the configured manager
    profile. ``model``/``reasoning`` fall back to the config only when the
    resolved provider matches the configured manager provider (so an override to
    the *other* provider does not inherit a mismatched model name).
    """
    resolved_provider = provider or (config.manager.provider if config else None)
    if resolved_provider is None:
        raise ManagerLaunchError(
            "no manager provider: pass --provider claude|codex or run setup first"
        )
    if resolved_provider not in ("claude", "codex"):
        raise ManagerLaunchError(f"unknown provider {resolved_provider!r}")

    same_as_config = bool(config and config.manager.provider == resolved_provider)
    resolved_model = model or (config.manager.model if same_as_config else None)
    resolved_reasoning = reasoning or (config.manager.reasoning if same_as_config else None)
    return resolved_provider, resolved_model, resolved_reasoning


def build_launch(
    *,
    config: MMConfig | None,
    provider: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    objective: str | None = None,
    root: str | None = None,
    base_env: dict[str, str] | None = None,
) -> Launch:
    """Construct the interactive harness invocation (pure; no process spawn)."""
    root = root or repo_root()
    env = dict(base_env if base_env is not None else os.environ)
    bin_dir = os.path.join(root, "bin")
    # Prepend both the repo `bin/` (so the manager calls `mm`) and the provisioned
    # companion bin (so `lavish-axi` et al. resolve to the managed copy).
    from middle_manager.paths import tools_bin_dir

    prefixes = [bin_dir, str(tools_bin_dir())]
    env["PATH"] = os.pathsep.join([*prefixes, env.get("PATH", "")])
    env["MM_MANAGER_SESSION"] = "1"

    prov, mdl, rsn = resolve_profile(config, provider, model, reasoning)
    seed = _seed_prompt(objective, configured=config is not None)

    if prov == "claude":
        argv = ["claude"]
        if mdl:
            argv += ["--model", mdl]
        argv += ["--append-system-prompt", _ROLE]
        # Let the manager drive the control plane without a prompt per call; `mm`
        # itself is the authority gate, so allowing the wrapper is safe.
        argv += ["--allowedTools", "Bash(mm:*)", "Bash(./bin/mm:*)"]
        argv += [seed]
    else:  # codex
        argv = ["codex"]
        if mdl:
            argv += ["--model", mdl]
        if rsn:
            argv += ["-c", f"model_reasoning_effort={rsn}"]
        argv += [seed]

    return Launch(
        argv=argv,
        env=env,
        cwd=root,
        provider=prov,
        model=mdl,
        reasoning=rsn,
        seed_prompt=seed,
    )


def start(launch: Launch) -> None:
    """Hand off to the harness, replacing the current process (does not return)."""
    from middle_manager.paths import ensure_layout

    ensure_layout()
    os.chdir(launch.cwd)
    try:
        os.execvpe(launch.argv[0], launch.argv, launch.env)
    except FileNotFoundError as exc:
        raise ManagerLaunchError(
            f"{launch.provider} CLI not found on PATH; install it and sign in "
            "(`mm doctor` shows harness status)"
        ) from exc
