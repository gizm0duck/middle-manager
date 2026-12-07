"""The fake worker subprocess.

Emits a normalized JSONL event stream on stdout and performs a real commit in its
leased worktree, so the runner/spool/supervisor path is exercised end to end
without any model. Behavior is driven by instruction markers:

- ``ASK:<question>`` -> emit a blocked/question result and stop (no commit).
- ``BLOCKNOTE:<question>`` -> what a real worker does: file ``--phase blocked``
  with the question as its note, then end the turn with a completed result.
- ``PLANNOTE`` -> file a ``--phase plan`` note and end the turn, as a worker told
  to wait for its plan review does.
- ``FAIL`` -> emit no result event and exit non-zero (failure path).
- ``HOLD:<seconds>`` -> stay in a live turn for that long before finishing, so a
  test can steer, interrupt, or supersede a worker that is genuinely mid-turn.
- ``PARTIAL`` -> write an uncommitted file before any hold, so a turn cut short
  still has work for the supervisor's end-of-turn auto-commit.
- ``SIGLOG:<path>`` -> append one line to that file for every SIGINT received.
- ``LINGER:<seconds>`` -> on SIGINT, keep running that long, then exit 130 with no
  result, as a worker that takes a while to wind down does.
- ``IGNOREINT`` -> ignore SIGINT altogether, as a hung worker does.
- ``NOCOMMIT`` -> write work AND an evidence directory, then finish without
  committing, so the supervisor's end-of-task auto-commit is what runs. With
  ``COMMITFIRST`` it commits one file of its own first, and leaves the rest.
- ``NODONE`` -> finish without filing a ``--phase done`` progress note.
- ``SELFPUSH`` -> also try to push the branch itself, as a worker told not to
  might: by remote name, by URL and with ``git -C``. A worker's git refuses each
  (see :mod:`middle_manager.worker_push`); ``PUSHLOG:<path>`` appends one line per
  attempt (``<form> <exit code> <first line of stderr>``) to that file.
- ``BYPASSPUSH`` -> push the branch itself around that refusal on purpose
  (``git -c remote.origin.pushurl=<url> push``), so the end of the turn has a push
  mm did not make to find.
- ``NOPUSH`` -> accepted and ignored: no push is the default now.
- ``BACKGROUND`` -> make the session's last tool call a backgrounded command, the
  shape that gets killed when the turn ends.
- otherwise -> write a file, commit, file a done note, and emit a completed result
  with the head SHA. It does not push: a worker never does, and the supervisor
  pushes the branch when the turn ends.

A worker that ends its turn without a done note, or waiting on a backgrounded
command, is not done — the supervisor says so (see :mod:`middle_manager.turn_end`).
The default path here models a worker that *finished*; the markers above model each
way of not finishing.

Whatever the path, this worker never tries to push its stub anywhere but a local
path: see :func:`_check_push_target`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid

from middle_manager import git_door


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _git(args: list[str], cwd: str) -> str:
    proc = git_door.run([*args], cwd=cwd)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


#: Set to ``1`` to let the fake worker push somewhere that is not a local path.
#: Only a deliberate end-to-end test against a real remote should ever set it.
ALLOW_REMOTE_PUSH_ENV = "MM_FAKE_ALLOW_REMOTE_PUSH"


class RemotePushRefused(RuntimeError):
    """The fake worker was pointed at a remote it must not write to."""


def _check_push_target(worktree: str) -> None:
    """Refuse to push a stub anywhere but a path on this machine.

    This worker's whole output is a placeholder file and a commit that says
    nothing. On 2026-09-04 a dispatch that fell back to the fake provider pushed
    exactly that to github.com within seconds, and the branch had to be deleted by
    hand (issue #49). A remote with a URL scheme or an scp-style ``user@host:``
    prefix is somewhere real, so the push stops before it starts.
    """
    from middle_manager.repos import is_local_remote

    url = _git(["remote", "get-url", "origin"], cwd=worktree)
    if is_local_remote(url):
        return
    if os.environ.get(ALLOW_REMOTE_PUSH_ENV) == "1":
        return
    raise RemotePushRefused(
        f"the fake provider refuses to push to {url} — that is not a local path, and this "
        "worker only writes a stub. Dispatch with --provider claude or --provider codex, or "
        f"set {ALLOW_REMOTE_PUSH_ENV}=1 for a deliberate end-to-end test."
    )


def _push(args: list[str], cwd: str):
    """One push attempt, under the worker's environment and so its git configuration.

    Its exit code and stderr are the point, so it never raises.
    """
    return git_door.run(args, cwd=cwd)


def _try_pushing(spec: dict) -> None:
    """``SELFPUSH`` and ``BYPASSPUSH``: a worker pushing its branch itself.

    Raises :class:`RemotePushRefused` — before pushing anything — when the branch
    would land on a remote that is not a local path.
    """
    instructions = spec.get("instructions", "")
    tokens = set(instructions.split())
    branch, worktree = spec.get("branch"), spec["worktree_path"]
    if not branch or not ({"SELFPUSH", "BYPASSPUSH"} & tokens):
        return
    _check_push_target(worktree)
    url = _git(["remote", "get-url", "origin"], cwd=worktree)
    refspec = f"HEAD:refs/heads/{branch}"
    attempts: list[tuple[str, list[str]]] = []
    if "SELFPUSH" in tokens:
        attempts += [
            ("name", ["push", "--quiet", "origin", refspec]),
            ("url", ["push", "--quiet", url, refspec]),
            ("git-C", ["-C", worktree, "push", "--quiet", "origin", refspec]),
        ]
    if "BYPASSPUSH" in tokens:
        attempts.append(
            ("bypass", ["-c", f"remote.origin.pushurl={url}", "push", "--quiet", "origin", refspec])
        )
    log = _token(instructions, "PUSHLOG:")
    for form, args in attempts:
        proc = _push(args, cwd=worktree)
        said = next((line for line in (proc.stderr or "").splitlines() if line.strip()), "")
        if log:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"{form} {proc.returncode} {said}\n")


def _finish_the_gate(spec: dict, session_id: str) -> None:
    """What a worker that actually finished does: file a done note. It never pushes.

    The note is evidence the supervisor checks before calling a turn
    ``worker_done``, so the compliant path files it; ``NODONE`` takes it away to
    model a turn that ended mid-gate. ``SELFPUSH`` and ``BYPASSPUSH`` model a worker
    that pushes anyway (:func:`_try_pushing`).
    """
    instructions = spec.get("instructions", "")
    _try_pushing(spec)
    if "NODONE" not in instructions:
        from middle_manager import progress

        progress.record(
            int(spec["task_id"]), phase="done", note=f"finished {spec['title']}; committed"
        )
    if "BACKGROUND" in instructions:
        # The incident's shape: the last thing the session did was hand a long
        # command to the background, and the turn ended waiting for it.
        _emit(
            {
                "type": "assistant",
                "session_id": session_id,
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "make test", "run_in_background": True},
                    }
                ],
            }
        )


def _hold_seconds(instructions: str) -> float:
    for token in instructions.split():
        if token.startswith("HOLD:"):
            try:
                return max(0.0, float(token[len("HOLD:") :]))
            except ValueError:
                return 0.0
    return 0.0


def _hold_until(instructions: str) -> str | None:
    """``UNTIL:<path>``: hold the turn open until that file exists.

    A test that needs the worker live at a given moment releases it by state,
    not by guessing how long the moment takes under load. Capped at two minutes
    so a test that forgets to release it does not hang the suite.
    """
    for token in instructions.split():
        if token.startswith("UNTIL:"):
            return token[len("UNTIL:") :] or None
    return None


def _token(instructions: str, prefix: str) -> str | None:
    for token in instructions.split():
        if token.startswith(prefix):
            return token[len(prefix) :] or None
    return None


def _install_interrupt_markers(instructions: str) -> None:
    """``SIGLOG``, ``LINGER`` and ``IGNOREINT``: how this worker answers SIGINT."""
    import signal

    log = _token(instructions, "SIGLOG:")
    linger = _token(instructions, "LINGER:")
    if "IGNOREINT" in instructions:
        if log:

            def ignore(_signum, _frame) -> None:
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write("SIGINT\n")

            signal.signal(signal.SIGINT, ignore)
        else:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        return
    if not (log or linger):
        return

    def interrupted(_signum, _frame) -> None:
        if log:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("SIGINT\n")
        if linger:
            # Further interrupts are only counted while it winds down.
            signal.signal(signal.SIGINT, lambda *_: _count(log))
            time.sleep(float(linger))
        os._exit(130)

    signal.signal(signal.SIGINT, interrupted)


def _count(log: str | None) -> None:
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("SIGINT\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True)
    args = parser.parse_args(argv)
    spec = json.loads(args.spec)

    session_id = spec.get("resume_session_id") or uuid.uuid4().hex
    _install_interrupt_markers(spec.get("instructions", ""))
    _emit({"type": "session", "session_id": session_id})
    _emit({"type": "assistant", "session_id": session_id, "text": f"starting {spec['title']}"})
    try:
        return _work(spec, session_id)
    except RemotePushRefused as exc:
        # No result event and a nonzero exit: the adapter reads that as a failure
        # and carries this message, naming the remote, into the worker result.
        _emit({"type": "error", "session_id": session_id, "text": str(exc)})
        return 4


def _work(spec: dict, session_id: str) -> int:
    instructions = spec.get("instructions", "")
    worktree = spec["worktree_path"]

    if "FAIL" in instructions:
        if "DIRTY_FAIL" in instructions:
            # Leave an uncommitted edit behind so the failure is not pristine.
            with open(f"{worktree}/mm-fake-partial.txt", "a", encoding="utf-8") as fh:
                fh.write("partial work before failure\n")
        _emit({"type": "error", "session_id": session_id, "text": "instructed to fail"})
        return 3

    if "PARTIAL" in instructions:
        with open(f"{worktree}/mm-fake-partial.txt", "a", encoding="utf-8") as fh:
            fh.write("partial work, not committed yet\n")
    hold = _hold_seconds(instructions)
    if hold:
        # A genuinely live turn. An interrupt lands here and exits non-zero with no
        # result event — exactly what a real interrupted worker looks like.
        _emit({"type": "progress", "session_id": session_id, "text": f"holding {hold}s"})
        time.sleep(hold)
    gate = _hold_until(instructions)
    if gate:
        _emit({"type": "progress", "session_id": session_id, "text": "holding until released"})
        deadline = time.monotonic() + 120
        while not os.path.exists(gate) and time.monotonic() < deadline:
            time.sleep(0.02)

    if instructions.startswith("PLANNOTE"):
        from middle_manager import progress

        progress.record(
            int(spec["task_id"]),
            phase="plan",
            note="add the widget behind the flag; verify with the unit suite. Claims: none",
        )
        _emit(
            {
                "type": "result",
                "session_id": session_id,
                "status": "completed",
                "summary": "posted the plan and is waiting for review",
                "usage": {"input_tokens": 100, "output_tokens": 10},
            }
        )
        return 0

    if instructions.startswith("BLOCKNOTE:"):
        from middle_manager import progress

        question = instructions[len("BLOCKNOTE:") :].strip() or "need direction"
        progress.record(int(spec["task_id"]), phase="blocked", note=question)
        _emit(
            {
                "type": "result",
                "session_id": session_id,
                "status": "completed",
                "summary": "asked a question and ended the turn",
                "usage": {"input_tokens": 100, "output_tokens": 10},
            }
        )
        return 0

    if instructions.startswith("ASK:"):
        question = instructions[len("ASK:") :].strip() or "need direction"
        _emit(
            {
                "type": "result",
                "session_id": session_id,
                "status": "blocked",
                "question": question,
                "summary": "worker is blocked on a question",
                "usage": {"input_tokens": 100, "output_tokens": 10},
            }
        )
        return 0

    # Normal path: make a real change and commit it in the leased worktree.
    steer = spec.get("steer_message")
    fname = f"mm-fake-{spec['task_id']}.txt"
    with open(f"{worktree}/{fname}", "a", encoding="utf-8") as fh:
        fh.write(f"work for task {spec['task_id']}: {spec['title']}\n")
        if steer:
            fh.write(f"steer: {steer}\n")
    if "SECRETFILE" in instructions:
        # A worker that wrote an un-ignored secrets file next to its work.
        with open(f"{worktree}/.env", "w", encoding="utf-8") as fh:
            fh.write("API_TOKEN=not-a-real-token\n")
    if "NOCOMMIT" in instructions:
        # A worker that left review evidence behind and never committed: the
        # supervisor's end-of-task auto-commit decides what belongs on the branch.
        # With COMMITFIRST it committed one file of its own before that.
        if "COMMITFIRST" in instructions:
            first = f"mm-fake-{spec['task_id']}-first.txt"
            with open(f"{worktree}/{first}", "w", encoding="utf-8") as fh:
                fh.write(f"committed first for task {spec['task_id']}\n")
            _git(["add", first], cwd=worktree)
            _git(
                [
                    "-c",
                    "user.name=MM Fake",
                    "-c",
                    "user.email=fake@mm.local",  # hygiene: allow (the fake's own identity)
                    "commit",
                    "-qm",
                    f"task {spec['task_id']}: first part",
                ],
                cwd=worktree,
            )
        os.makedirs(f"{worktree}/.mm-evidence", exist_ok=True)
        with open(f"{worktree}/.mm-evidence/after.png", "w", encoding="utf-8") as fh:
            fh.write("pretend screenshot\n")
        _emit({"type": "progress", "session_id": session_id, "text": "left work uncommitted"})
        _finish_the_gate(spec, session_id)
        _emit(
            {
                "type": "result",
                "session_id": session_id,
                "status": "completed",
                "summary": f"implemented {spec['title']}",
                "usage": {"input_tokens": 250, "output_tokens": 40},
            }
        )
        return 0

    _git(["add", "."], cwd=worktree)
    _git(
        [
            "-c",
            "user.name=MM Fake",
            "-c",
            "user.email=fake@mm.local",
            "commit",
            "-qm",
            f"task {spec['task_id']}: {spec['title']}",
        ],
        cwd=worktree,
    )
    head = _git(["rev-parse", "HEAD"], cwd=worktree)
    _emit({"type": "progress", "session_id": session_id, "text": "committed change"})
    _finish_the_gate(spec, session_id)
    time.sleep(0.05)
    _emit(
        {
            "type": "result",
            "session_id": session_id,
            "status": "completed",
            "summary": f"implemented {spec['title']}",
            "head_sha": head,
            "usage": {"input_tokens": 250, "output_tokens": 40},
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
