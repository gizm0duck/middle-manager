"""Routines: the manifest's refusals, running, judgment, history, offers, views and the pages."""

from __future__ import annotations

import json
import re
from datetime import UTC
from datetime import datetime as dt
from datetime import timedelta as td
from pathlib import Path

import pytest

from middle_manager import cli, deck
from middle_manager.command_center import routine_demo, routines, routines_page, server, wake
from middle_manager.state import init_db
from test_command_center import TOKEN, _get, _post

HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'


@pytest.fixture
def conn(mm_home):
    return init_db()


@pytest.fixture
def app(conn):
    return server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)


_WRITE = (
    "import json, os, pathlib\n"
    "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps({out}))\n"
)


def _manifest(**over) -> dict:
    spec = {
        "name": "check",
        "title": "Daily check",
        "goal": "Check the things.",
        "inputs": [{"name": "who", "type": "string", "default": "everyone"}],
        "steps": [
            {
                "id": "collect",
                "type": "script",
                "run": ["python3", "scripts/collect.py"],
                "timeout": 20,
            }
        ],
        "outputs": {"summary": "string", "items": "list"},
        "view": {
            "sections": [
                {"type": "table", "path": "items", "columns": [{"key": "name"}]},
            ]
        },
        "efficiency": {"expected_seconds": 5, "model_tier": "small"},
    }
    spec.update(over)
    return spec


def _make(spec: dict | None = None, scripts: dict[str, str] | None = None) -> routines.Routine:
    spec = spec or _manifest()
    folder = routines.routines_dir() / spec["name"]
    (folder / "scripts").mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text("# Check\n\nJudgment lives here.\n")
    for rel, text in (
        scripts
        or {"scripts/collect.py": _WRITE.format(out='{"summary": "ok", "items": [{"name": "a"}]}')}
    ).items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(text)
    (folder / "routine.json").write_text(json.dumps(spec))
    return routines.load(spec["name"])


def _refused(spec, folder=None) -> str:
    with pytest.raises(routines.RoutineError) as err:
        routines.validate(spec, folder)
    return str(err.value)


# --------------------------------------------------------------------------- the manifest


def test_a_manifest_lists_every_problem_at_once(mm_home) -> None:
    spec = _manifest(colour="blue")
    spec["steps"] = [
        {"id": "a", "type": "script", "run": ["python3", "/etc/evil.py"], "timeout": 99999},
        {"id": "b", "type": "script", "run": ["python3", "../outside.py"]},
        {
            "id": "c",
            "type": "judgment",
            "prompt": "Sort",
            "input": "nope.json",
            "output": "bad/name.json",
        },
        {"id": "d", "type": "magic"},
        {"id": "e", "type": "script", "run": "python3 scripts/x.py", "shell": True},
    ]
    spec["efficiency"] = {"expected_seconds": -1, "model_tier": "huge"}
    text = _refused(spec)
    for expected in (
        "unknown top-level field(s) colour",
        "step 'a'.timeout",
        "runs '/etc/evil.py'",
        "runs '../outside.py'",
        "step 'c'.input 'nope.json' is not written by an earlier step",
        "step 'c'.output 'bad/name.json'",
        "steps[3].type 'magic'",
        "steps[4] has unknown field(s) shell",
        "efficiency.expected_seconds",
        "efficiency.model_tier 'huge'",
    ):
        assert expected in text, expected


def test_a_view_refuses_unknown_sections_and_bad_paths(mm_home) -> None:
    view = {
        "sections": [
            {"type": "chart", "path": "items"},
            {"type": "table", "path": "items..name", "columns": [{"key": "name"}]},
            {"type": "list", "path": "elsewhere", "item": {"title": "t"}},
            {"type": "stats", "items": [{"label": "X", "path": "items.0", "tone": "pink"}]},
            {"type": "map", "path": "items"},
            {"type": "map", "path": "items"},
            {"type": "text", "path": "summary", "html": "<b>"},
        ]
    }
    text = _refused(_manifest(view=view))
    for expected in (
        "view.sections[0].type 'chart' must be one of stats, table, list, timeline, text, map, "
        "compare",
        "'items..name' must be a path",
        "'elsewhere' starts at 'elsewhere', which is not an output",
        "tone 'pink'",
        "at most one map section",
        "has unknown field(s) html",
    ):
        assert expected in text, expected
    with pytest.raises(routines.RoutineError):
        routines.validate_view({"sections": [{"type": "nope"}]})


def test_the_folder_is_checked_too(mm_home) -> None:
    folder = routines.routines_dir() / "check"
    folder.mkdir(parents=True)
    (folder / "view.html").write_text("<p>{{ secrets.key }}</p>")
    text = _refused(_manifest(), folder)
    assert "'scripts/collect.py', which is not a file" in text
    assert "SKILL.md is missing" in text
    assert "'secrets.key' starts at 'secrets'" in text


def test_inputs_are_typed_and_unknown_ones_refused(mm_home) -> None:
    spec = routines.validate(
        _manifest(
            inputs=[
                {"name": "n", "type": "integer", "default": 3},
                {"name": "flag", "type": "boolean"},
                {"name": "pick", "type": "choice", "choices": ["a", "b"]},
            ]
        )
    )
    assert routines.coerce_inputs(spec, {"pick": "b"}) == {"n": 3, "flag": False, "pick": "b"}
    with pytest.raises(routines.RoutineError) as err:
        routines.coerce_inputs(spec, {"n": "x", "pick": "c", "other": "1"})
    text = str(err.value)
    assert "'other' is not an input" in text and "n is a whole number" in text
    assert "pick must be one of a, b" in text
    with pytest.raises(routines.RoutineError, match="control characters"):
        routines.coerce_inputs(spec, {"pick": "a", "n": 1, "flag": True} | {"pick": "a\nb"})


# --------------------------------------------------------------------------- running


@pytest.mark.integration
def test_script_steps_get_their_paths_and_inputs_in_the_environment(conn, monkeypatch) -> None:
    monkeypatch.setenv("SOME_SECRET_TOKEN", "do-not-pass")
    dump = (
        "import json, os, pathlib\n"
        "env = {k: v for k, v in os.environ.items() if k.startswith('MM_') or 'SECRET' in k}\n"
        "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps(env))\n"
    )
    second = (
        "import json, os, pathlib, sys\n"
        "prev = json.loads(pathlib.Path(os.environ['MM_PREV_OUTPUT']).read_text())\n"
        "out = {'summary': 'ok', 'items': [], 'env': prev, 'argv': sys.argv[1:]}\n"
        "pathlib.Path(os.environ['MM_OUTPUT']).write_text(json.dumps(out))\n"
    )
    spec = _manifest(
        steps=[
            {"id": "one", "type": "script", "run": ["python3", "scripts/one.py"]},
            {"id": "two", "type": "script", "run": ["python3", "scripts/two.py", "a; rm -rf ~"]},
        ]
    )
    routine = _make(spec, {"scripts/one.py": dump, "scripts/two.py": second})
    row = routines.start_run(conn, routine, {"who": "$(touch pwned) `id` ; --force"})
    row = routines.advance(conn, row["run_id"])

    assert row["status"] == "succeeded", row["error"]
    out = routines.output_of(row)
    env = out["env"]
    run_dir = Path(row["run_dir"])
    assert env["MM_INPUT_WHO"] == "$(touch pwned) `id` ; --force"
    assert env["MM_RUN_DIR"] == str(run_dir) and env["MM_RUN_ID"] == row["run_id"]
    assert env["MM_STATE_DIR"] == str(routine.state_dir)
    assert env["MM_INPUTS"] == str(run_dir / "inputs.json")
    assert env["MM_PREV_OUTPUT"] == ""
    assert env["MM_STEP_OUTPUT"] == str(run_dir / "one.json")
    assert "SOME_SECRET_TOKEN" not in env, "only a fixed set of variables is passed on"
    assert out["argv"] == ["a; rm -rf ~"], "arguments are passed as-is, never through a shell"
    assert not (routine.folder / "pwned").exists() and not Path("pwned").exists()
    assert json.loads((run_dir / "inputs.json").read_text())["who"].startswith("$(touch")


@pytest.mark.integration
def test_a_step_is_killed_at_its_timeout(conn) -> None:
    spec = _manifest(
        steps=[
            {"id": "slow", "type": "script", "run": ["python3", "scripts/slow.py"], "timeout": 1}
        ]
    )
    routine = _make(spec, {"scripts/slow.py": "import time\ntime.sleep(30)\n"})
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["status"] == "failed"
    assert "timed out after 1 s" in row["error"]
    assert routines.steps_of(row)[0]["status"] == "timed_out"
    assert row["duration_s"] < 10


@pytest.mark.integration
def test_a_failing_step_stops_the_run_with_its_stderr_kept(conn) -> None:
    spec = _manifest(
        steps=[
            {"id": "bad", "type": "script", "run": ["python3", "scripts/bad.py"]},
            {"id": "never", "type": "script", "run": ["python3", "scripts/bad.py"]},
        ]
    )
    routine = _make(spec, {"scripts/bad.py": "import sys\nsys.exit('nope ' + 'x')\n"})
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["status"] == "failed" and "exited 1" in row["error"]
    assert [s["status"] for s in routines.steps_of(row)] == ["failed", "skipped"]
    assert "nope x" in (Path(row["run_dir"]) / "logs" / "bad.stderr.txt").read_text()


@pytest.mark.integration
def test_an_output_missing_a_declared_field_fails(conn) -> None:
    routine = _make(scripts={"scripts/collect.py": _WRITE.format(out='{"summary": "ok"}')})
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["status"] == "failed" and "no 'items'" in row["error"]


@pytest.mark.integration
def test_incremental_state_survives_across_runs(conn) -> None:
    counter = (
        "import json, os, pathlib\n"
        "s = pathlib.Path(os.environ['MM_STATE_DIR']) / 'seen.json'\n"
        "n = json.loads(s.read_text())['n'] + 1 if s.exists() else 1\n"
        "s.write_text(json.dumps({'n': n}))\n"
        "out = {'summary': f'run {n}', 'items': [{'name': str(n)}]}\n"
        "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps(out))\n"
    )
    routine = _make(scripts={"scripts/collect.py": counter})
    for _ in range(3):
        last = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert last["summary"] == "run 3"
    assert json.loads((routine.state_dir / "seen.json").read_text()) == {"n": 3}


def _judgment_routine() -> routines.Routine:
    spec = _manifest(
        steps=[
            {"id": "collect", "type": "script", "run": ["python3", "scripts/collect.py"]},
            {
                "id": "sort",
                "type": "judgment",
                "prompt": "Sort them by urgency.",
                "output": "sorted.json",
            },
        ]
    )
    return _make(spec)


@pytest.mark.integration
def test_a_run_stops_at_judgment_then_finishes(conn, capsys) -> None:
    routine = _judgment_routine()
    assert cli.main(["routine", "run", "check"]) == 0
    printed = capsys.readouterr().out
    row = routines.runs_of(conn, "check")[0]
    assert row["status"] == "waiting"
    assert "read the routine's skill: " + str(routine.skill) in printed
    assert "read the input: " + str(Path(row["run_dir"]) / "collect.json") in printed
    assert "write the result to: " + str(Path(row["run_dir"]) / "sorted.json") in printed
    assert f"mm routine finish {row['run_id']}" in printed
    (req,) = wake.pending(conn)
    assert req["kind"] == wake.ROUTINE_RUN, "a turn that loses the printout still finds it"

    out = Path(row["run_dir"]) / "mine.json"
    out.write_text(json.dumps({"summary": "x", "items": [{"name": "b"}]}))
    code = cli.main(
        [
            "routine",
            "finish",
            row["run_id"],
            "--output",
            str(out),
            "--summary",
            "Two sorted",
            "--tokens",
            "1200",
            "--cost",
            "0.002",
            "--model",
            "small-one",
        ]
    )
    assert code == 0
    row = routines.get_run(conn, row["run_id"])
    assert row["status"] == "succeeded" and row["summary"] == "Two sorted"
    assert wake.pending(conn) == [], "finishing the run handles its request"
    assert (row["tokens"], row["cost"], row["model"]) == (1200, 0.002, "small-one")
    assert routines.output_of(row)["items"] == [{"name": "b"}]
    assert [s["status"] for s in routines.steps_of(row)] == ["ok", "ok"]


@pytest.mark.integration
def test_continue_runs_the_steps_after_a_judgment(conn) -> None:
    spec = _manifest(
        steps=[
            {"id": "collect", "type": "script", "run": ["python3", "scripts/collect.py"]},
            {"id": "sort", "type": "judgment", "prompt": "Sort.", "output": "sorted.json"},
            {"id": "format", "type": "script", "run": ["python3", "scripts/format.py"]},
        ]
    )
    fmt = (
        "import json, os, pathlib\n"
        "prev = json.loads(pathlib.Path(os.environ['MM_PREV_OUTPUT']).read_text())\n"
        "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps("
        "{'summary': 'formatted', 'items': prev['picked']}))\n"
    )
    routine = _make(spec, {"scripts/collect.py": _WRITE.format(out="{}"), "scripts/format.py": fmt})
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    with pytest.raises(routines.RoutineError, match="write the judgment step's output first"):
        routines.continue_run(conn, row["run_id"])
    with pytest.raises(routines.RoutineError, match="steps remain after sort"):
        routines.finish_run(conn, row["run_id"], output=Path("x"), summary="s")
    (Path(row["run_dir"]) / "sorted.json").write_text(json.dumps({"picked": [{"name": "z"}]}))
    row = routines.continue_run(conn, row["run_id"], tokens=10, cost=0.001)
    assert row["status"] == "succeeded" and row["summary"] == "formatted"
    assert row["tokens"] == 10
    with pytest.raises(routines.RoutineError, match="only a waiting run goes on"):
        routines.continue_run(conn, row["run_id"])


@pytest.mark.integration
def test_runs_are_recorded_with_their_history(conn, capsys) -> None:
    _make()
    assert cli.main(["routine", "run", "check", "--input", "who=ana"]) == 0
    assert cli.main(["routine", "run", "check"]) == 0
    capsys.readouterr()
    assert cli.main(["routine", "runs", "check", "--json"]) == 0
    runs = json.loads(capsys.readouterr().out)
    assert len(runs) == 2
    first = runs[1]
    assert first["inputs"] == {"who": "ana"} and first["started_by"] == "cli"
    assert first["status"] == "succeeded" and first["duration_s"] is not None
    assert first["steps"][0]["id"] == "collect" and first["steps"][0]["exit_code"] == 0
    assert Path(first["output_path"]).name == "output.json"
    assert cli.main(["routine", "run", "check", "--input", "nope=1"]) == 1
    assert "'nope' is not an input" in capsys.readouterr().err


def test_one_run_at_a_time(conn) -> None:
    routine = _make()
    routines.start_run(conn, routine)
    with pytest.raises(routines.RoutineBusy, match="already running"):
        routines.start_run(conn, routine)


@pytest.mark.integration
def test_acking_a_waiting_run_drops_it_instead_of_leaving_it_waiting(conn, capsys) -> None:
    _judgment_routine()
    assert cli.main(["routine", "run", "check"]) == 0
    (req,) = wake.pending(conn)
    capsys.readouterr()
    assert cli.main(["app", "ack", str(req["id"]), "--note", "no longer needed"]) == 0
    out = capsys.readouterr().out
    row = routines.runs_of(conn, "check")[0]
    assert f"routine run {row['run_id']} closed without its judgment step" in out
    assert row["status"] == "failed"
    assert row["error"] == "set aside by the manager without its judgment step: no longer needed"
    assert [s["status"] for s in routines.steps_of(row)] == ["ok", "skipped"]
    assert wake.pending(conn) == []
    assert routines.set_aside(conn, row["run_id"]) is None, "only a waiting run is dropped"


@pytest.mark.integration
def test_new_scaffolds_a_runnable_routine(conn, capsys) -> None:
    assert cli.main(["routine", "new", "weekly", "--title", "Weekly", "--goal", "Look."]) == 0
    folder = routines.routines_dir() / "weekly"
    assert (folder / "SKILL.md").read_text().startswith("---\nname: weekly")
    assert (folder / "scripts" / "collect.py").is_file()
    assert cli.main(["routine", "run", "weekly"]) == 0
    assert routines.runs_of(conn, "weekly")[0]["status"] == "succeeded"
    assert cli.main(["routine", "new", "weekly", "--title", "W", "--goal", "G"]) == 1


# --------------------------------------------------------------------------- offers


def _offer(conn, title="Check the deploys"):
    draft = _manifest(name="deploy-check", title=title)
    return routines.suggest(
        conn, title=title, why="You asked three mornings in a row.", draft=draft
    )


def test_an_offer_goes_on_the_deck_once_per_fingerprint(conn) -> None:
    key, verb = _offer(conn)
    assert verb == "offered" and key.startswith("routine-suggest:")
    card = deck.find(conn, key)
    assert card.title == "Make “Check the deploys” a routine?"
    assert [o.value for o in card.options] == ["create", "later", "never"]
    assert next(o for o in card.options if o.recommended).value == "create"
    assert "three mornings" in card.body and "collect" in card.body
    again, verb = _offer(conn, "check  the DEPLOYS")
    assert again == key and verb == "updated the open offer"
    assert sum(1 for c in deck.open_cards(conn) if c.key.startswith("routine-suggest:")) == 1


def test_never_is_remembered(conn) -> None:
    key, _ = _offer(conn)
    _, _, next_step = deck.answer(conn, key, action="answer", value="never")
    assert "never offer" in next_step
    with pytest.raises(routines.RoutineError, match="said never"):
        _offer(conn)


@pytest.mark.integration
def test_never_from_the_command_line_is_remembered_too(conn, mm_home) -> None:
    # `mm deck answer` loads the deck alone, not the Command Center: the routine's hook
    # must still run, or "Never" is recorded on the card and the offer comes back.
    import os
    import subprocess
    import sys

    import middle_manager

    key, _ = _offer(conn)
    src = os.path.dirname(os.path.dirname(middle_manager.__file__))
    env = dict(os.environ, MM_HOME=str(mm_home), PYTHONPATH=src)
    env.pop("MM_WORKER", None)
    done = subprocess.run(
        [sys.executable, "-m", "middle_manager", "deck", "answer", key, "--answer", "never"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "never offer" in done.stdout
    with pytest.raises(routines.RoutineError, match="said never"):
        _offer(conn)


def test_not_now_holds_the_offer_back(conn) -> None:
    key, _ = _offer(conn)
    deck.answer(conn, key, action="answer", value="later")
    with pytest.raises(routines.RoutineError, match="not now"):
        _offer(conn)


def test_create_it_scaffolds_the_draft(conn) -> None:
    key, _ = _offer(conn)
    _, _, next_step = deck.answer(conn, key, action="answer", value="create")
    routine = routines.load("deploy-check")
    assert "scaffolded" in next_step and str(routine.folder) in next_step
    assert (routine.folder / "scripts" / "collect.py").is_file()
    assert routine.manifest["title"] == "Check the deploys"
    with pytest.raises(routines.RoutineError, match="already a routine"):
        _offer(conn)


def test_a_bad_draft_is_refused_before_it_reaches_the_deck(conn) -> None:
    with pytest.raises(routines.RoutineError, match="unknown top-level"):
        routines.suggest(conn, title="T", why="w", draft={**_manifest(), "x": 1})
    assert deck.open_cards(conn) == []


# --------------------------------------------------------------------------- views


def _every_section_routine(conn):
    spec = _manifest(
        outputs={
            "summary": "string",
            "items": "list",
            "notes": "string",
            "map": "object",
            "counts": "object",
            "events": "list",
        },
        view={
            "sections": [
                {
                    "type": "stats",
                    "title": HOSTILE,
                    "items": [{"label": HOSTILE, "path": "counts.n", "tone": "risk"}],
                },
                {
                    "type": "table",
                    "path": "items",
                    "columns": [
                        {"key": "name", "link": "url"},
                        {"key": "state", "tones": {"bad": "risk"}},
                    ],
                },
                {
                    "type": "list",
                    "path": "items",
                    "item": {"title": "name", "meta": "state", "body": "body", "link": "url"},
                },
                {
                    "type": "timeline",
                    "path": "events",
                    "item": {"when": "at", "title": "what", "body": "body"},
                },
                {"type": "text", "path": "notes"},
                {"type": "map", "path": "map"},
                {"type": "compare", "path": "items", "key": "name", "fields": ["state"]},
            ]
        },
    )
    item = {"name": HOSTILE, "state": "bad", "body": HOSTILE, "url": "javascript:alert(1)"}
    out = {
        "summary": "ok",
        "items": [item, {"name": "kept", "state": "fine"}],
        "notes": f"**Bold** {HOSTILE}",
        "counts": {"n": 4},
        "events": [{"at": "07:00", "what": HOSTILE, "body": HOSTILE}],
        "map": {
            "key": "m",
            "title": HOSTILE,
            "summary": ["s"],
            "statuses": [{"id": "ok", "label": "OK", "icon": "✓", "tone": "good"}],
            "lanes": [{"id": "a", "title": "A"}],
            "nodes": [{"id": "n", "lane": "a", "title": "Node", "status": "ok", "desc": HOSTILE}],
            "edges": [],
        },
    }
    copy = (
        "import os, pathlib, shutil\n"
        "shutil.copyfile(pathlib.Path(os.environ['MM_ROUTINE_DIR']) / 'fixture.json',"
        " os.environ['MM_STEP_OUTPUT'])\n"
    )
    routine = _make(spec, {"scripts/collect.py": copy, "fixture.json": json.dumps(out)})
    routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    # A second run where one item changed state and one is gone.
    (routine.folder / "fixture.json").write_text(
        json.dumps({**out, "items": [{**item, "state": "worse"}]})
    )
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    return routine, row


@pytest.mark.integration
def test_every_section_type_renders_with_hostile_text_escaped(app, conn) -> None:
    routine, row = _every_section_routine(conn)
    assert row["status"] == "succeeded", row["error"]
    body = _get(app, f"/routines/check/runs/{row['run_id']}").body
    for kind in ("stats", "table", "list", "timeline", "text", "map", "compare"):
        assert f'data-section="{kind}"' in body, kind
    assert HOSTILE not in body.replace('id="mp-data">', "")
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in body
    assert 'href="javascript' not in body
    assert "<strong>Bold</strong>" in body
    assert 'id="mp-data"' in body and "\\u003cscript" in body
    assert "Changed (1)" in body and "Gone (1)" in body and "worse" in body
    assert "rt-tone-risk" in body


@pytest.mark.integration
def test_a_custom_view_runs_in_a_frame_with_no_scripts(app, conn) -> None:
    routine = _make()
    (routine.folder / "view.html").write_text(
        "<h2>Custom</h2><p>First: {{ items.0.name }}</p><script>alert(1)</script>"
    )
    script = _WRITE.format(out=json.dumps({"summary": "s", "items": [{"name": HOSTILE}]}))
    (routine.folder / "scripts" / "collect.py").write_text(script)
    row = routines.advance(conn, routines.start_run(conn, routines.load("check"))["run_id"])
    body = _get(app, f"/routines/check/runs/{row['run_id']}").body
    frame = body[body.index('<iframe class="cc-doc-frame" sandbox="') :]
    frame = frame[: frame.index("</iframe>")]
    sandbox = frame.split('sandbox="', 1)[1].split('"', 1)[0]
    assert "allow-scripts" not in sandbox
    assert "<script" not in frame, "everything inside srcdoc is escaped"
    assert "&amp;lt;script&amp;gt;alert(&amp;quot;x" in frame, "values are escaped, then the doc"
    assert "routine-data" in frame


# --------------------------------------------------------------------------- the app


def test_running_from_the_app_needs_the_token(app, conn) -> None:
    _make()
    assert _post(app, "/api/routines/check/run", {}, token=None).status == 403
    assert _post(app, "/api/routines/check/run", {}, token="wrong").status == 403
    assert _post(app, "/api/routines/check/run", {}, origin="http://evil.test").status == 403
    assert routines.runs_of(conn, "check") == []


@pytest.mark.integration
def test_a_script_only_routine_runs_from_the_app(app, conn) -> None:
    _make()
    r = _post(app, "/api/routines/check/run", {"input.who": "ben"})
    data = json.loads(r.body)
    assert r.status == 200 and data["ok"] and not data["judgment"]
    routines.wait_for_background()
    status = json.loads(_get(app, f"/api/routines/check/runs/{data['run']}").body)
    assert status["status"] == "succeeded"
    row = routines.get_run(conn, data["run"])
    assert row["started_by"] == "app" and json.loads(row["inputs"]) == {"who": "ben"}
    page_ = _get(app, "/routines/check").body
    assert "Latest result" in page_ and data["run"] in page_


@pytest.mark.integration
def test_a_judgment_routine_from_the_app_wakes_the_manager(app, conn) -> None:
    _judgment_routine()
    data = json.loads(_post(app, "/api/routines/check/run", {}).body)
    routines.wait_for_background()
    assert routines.get_run(conn, data["run"])["status"] == "waiting"
    (req,) = wake.pending(conn)
    assert req["kind"] == "app_routine_run" == wake.ROUTINE_RUN
    assert f"mm routine finish {data['run']}" in req["ack"]
    assert "sorted.json" in req["summary"]
    out = Path(routines.get_run(conn, data["run"])["run_dir"]) / "sorted.json"
    out.write_text(json.dumps({"summary": "s", "items": []}))
    routines.finish_run(conn, data["run"], output=out, summary="Sorted")
    assert wake.pending(conn) == [], "finishing the run handles the request"


@pytest.mark.integration
def test_the_browser_cannot_inject_arguments_or_unknown_inputs(app, conn) -> None:
    spec = _manifest(
        steps=[{"id": "collect", "type": "script", "run": ["python3", "scripts/collect.py"]}]
    )
    echo = (
        "import json, os, pathlib, sys\n"
        "out = {'summary': 's', 'items': [], 'argv': sys.argv[1:],"
        " 'who': os.environ['MM_INPUT_WHO']}\n"
        "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps(out))\n"
    )
    _make(spec, {"scripts/collect.py": echo})
    bad = _post(app, "/api/routines/check/run", {"input.run": "rm", "input.who": "x"})
    assert bad.status == 400 and "'run' is not an input" in json.loads(bad.body)["error"]
    ok = _post(
        app,
        "/api/routines/check/run",
        {"input.who": "--help; touch pwned", "run": "evil", "steps": "[]", "env.PATH": "/x"},
    )
    data = json.loads(ok.body)
    routines.wait_for_background()
    out = routines.output_of(routines.get_run(conn, data["run"]))
    assert out["argv"] == [] and out["who"] == "--help; touch pwned"
    assert _post(app, "/api/routines/../../etc/run", {}).status == 404
    assert _post(app, "/api/routines/nothing-here/run", {}).status == 404


@pytest.mark.integration
def test_the_nav_badge_counts_waiting_and_newly_failed_runs(app, conn) -> None:
    _judgment_routine()
    routines.advance(conn, routines.start_run(conn, routines.load("check"))["run_id"])
    body = _get(app, "/replies").body
    assert 'Routines</span> <span class="cc-badge" aria-label="1 open">1</span>' in body
    nav = body[body.index('class="cc-nav"') :]
    assert nav.index(">Replies") < nav.index(">Routines") < nav.index(">Proposals")
    _get(app, "/routines")  # viewing the list clears the failed ones, not the waiting one
    assert routines.attention_count(conn) == 1


def test_the_trend_svg_marks_a_routine_getting_slower() -> None:
    steady = routines_page.trend_svg([30, 31, 30, 29, 31], label="duration")
    slower = routines_page.trend_svg([30, 31, 30, 45, 50, 52], label="duration")
    assert "<polyline" in steady and "rt-trend--slower" not in steady
    assert "rt-trend--slower" in slower and "getting slower" in slower
    assert routines_page.trend_svg([3], label="duration") == ""
    cost = routines_page.trend_svg([0.01, 0.01, 0.01, 0.05], label="cost", unit="cost")
    assert "rt-trend--slower" not in cost


@pytest.mark.integration
def test_the_pages_render_the_demo(app, conn, mm_home) -> None:
    waiting = routine_demo.seed(conn)["waiting"]
    listing = _get(app, "/routines").body
    assert "Weekly dependency freshness" in listing and "Morning PR triage" in listing
    assert "rt-trend--slower" in listing, "the demo's dependency check is getting slower"
    deps = _get(app, "/routines/dependency-freshness").body
    for marker in (
        'data-section="stats"',
        'data-section="table"',
        'data-section="compare"',
        "data-run-form",
        "History",
    ):
        assert marker in deps
    triage = _get(app, "/routines/morning-pr-triage").body
    assert 'data-section="list"' in triage and 'data-section="timeline"' in triage
    assert "Waiting on the manager" in triage
    run = _get(app, f"/routines/morning-pr-triage/runs/{waiting}").body
    assert "Steps" in run and "collect" in run
    skill = _get(app, "/routines/morning-pr-triage/skill").body
    assert "<h2>What only the model decides</h2>" in skill and "name: morning" not in skill
    assert _get(app, "/routines/nope").status == 404
    assert [r["kind"] for r in wake.pending(conn)] == ["app_routine_run"]


def test_a_routine_skill_page_renders_its_markdown() -> None:
    text = (
        "---\nname: x\n---\n# Title\n#### Deep\n- one\n- two\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    )
    out = routines_page.skill_html(text)
    assert "name: x" not in out
    assert "<h2>Title</h2>" in out and "<h3>Deep</h3>" in out
    assert "<ul><li>one</li><li>two</li></ul>" in out and "<td>1</td>" in out


# --------------------------------------------------------------------------- the skill


def test_the_routines_skill_is_laid_out_like_the_others() -> None:
    root = Path(__file__).resolve().parents[1]
    skill = root / ".agents" / "skills" / "routines" / "SKILL.md"
    text = skill.read_text()
    assert text.startswith("---\nname: routines\n") and "description:" in text
    link = root / ".claude" / "skills" / "routines"
    assert link.is_symlink() and str(link.readlink()) == "../../.agents/skills/routines"
    for phrase in (
        "mm routine suggest",
        "never",
        "cheapest",
        "mm routine finish",
        "mm routine due --start",
        "mm routine pause",
    ):
        assert phrase in text


# --------------------------------------------------------------------------- schedules

WINDOW = {"start": "07:00", "end": "22:00", "tz": "America/Los_Angeles"}


def _scheduled(**schedule) -> routines.Routine:
    return _make(_manifest(schedule=schedule or {"every": "10m"}))


def _ran(conn, at, *, status="succeeded", by="cli", name="check") -> None:
    stamp = at.isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO routine_runs (routine, run_id, started_by, started_at, updated_at, status, "
        "steps, current_step, inputs, run_dir) VALUES (?, ?, ?, ?, ?, ?, '[]', 0, '{}', '/x')",
        (name, at.strftime("%Y%m%d-%H%M%S") + "-abcd", by, stamp, stamp, status),
    )
    conn.commit()


def test_a_good_schedule_is_kept_and_written_back(mm_home) -> None:
    given = {"every": "1h", "between": WINDOW, "inputs": {"who": "ops"}}
    m = routines.validate(_manifest(schedule=given))
    assert m["schedule"] == {**given, "seconds": 3600}
    assert routines.to_spec(m)["schedule"] == given
    assert routines.validate(_manifest())["schedule"] is None
    assert "schedule" not in routines.to_spec(routines.validate(_manifest()))
    assert routines.validate(_manifest(schedule={"every": "1m"}))["schedule"]["seconds"] == 60


def test_a_bad_schedule_lists_every_problem_at_once(mm_home) -> None:
    text = _refused(
        _manifest(
            schedule={
                "every": "30s",
                "cron": "*/10 * * * *",
                "between": {"start": "7am", "end": "25:00", "tz": "Mars/Olympus", "x": 1},
                "inputs": {"who": "a\nb", "nope": 1},
            }
        )
    )
    for phrase in (
        "schedule has unknown field(s) cron",
        "shorter than the minimum of 1m",
        "schedule.between has unknown field(s) x",
        "schedule.between.start '7am'",
        "schedule.between.end '25:00'",
        "'Mars/Olympus' is not an IANA timezone",
        "schedule.inputs: 'nope' is not an input",
        "schedule.inputs: who cannot hold control characters",
    ):
        assert phrase in text, phrase
    assert "must be an interval like 10m" in _refused(_manifest(schedule={"every": "often"}))
    assert "schedule.every is required" in _refused(_manifest(schedule={}))
    assert "the window would be empty" in _refused(
        _manifest(schedule={"every": "1h", "between": {**WINDOW, "end": "07:00"}})
    )
    assert "schedule.between.tz is required" in _refused(
        _manifest(schedule={"every": "1h", "between": {"start": "07:00", "end": "09:00"}})
    )
    need = _manifest(inputs=[{"name": "repo", "type": "string"}], schedule={"every": "1h"})
    assert "schedule.inputs: repo is required" in _refused(need)


def test_due_needs_the_interval_since_the_last_run_of_any_kind(conn) -> None:
    routine = _scheduled(every="10m")
    now = dt(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert routines.due_status(conn, routine, now)["due"], "never run is due at once"
    _ran(conn, now - td(minutes=5), by="app")
    status = routines.due_status(conn, routine, now)
    assert not status["due"] and status["next_at"] == "2026-06-01T12:05:00+00:00"
    assert routines.due_status(conn, routine, now + td(minutes=4, seconds=59))["due"], (
        "a heartbeat a few seconds early still counts"
    )
    assert not routines.due_status(conn, routine, now + td(minutes=3, seconds=59))["due"]


def test_a_run_in_progress_holds_the_next_one_back(conn) -> None:
    routine = _scheduled(every="1m")
    now = dt(2026, 6, 1, 12, 0, tzinfo=UTC)
    for status in ("running", "waiting"):
        conn.execute("DELETE FROM routine_runs")
        _ran(conn, now - td(hours=1), status=status)
        s = routines.due_status(conn, routine, now)
        assert not s["due"] and s["in_progress"]["status"] == status
        assert routines.schedule_words(s, None, now) == "Next after the run in progress"


def test_the_window_is_on_its_own_clock_with_edges(conn, monkeypatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")  # the process's own clock must not matter
    routine = _scheduled(every="10m", between=WINDOW)
    # 07:00 Pacific in June is 14:00 UTC; 22:00 Pacific is 05:00 UTC the next day.
    opens = dt(2026, 6, 1, 14, 0, tzinfo=UTC)
    assert routines.due_status(conn, routine, opens)["due"], "the start counts"
    assert not routines.due_status(conn, routine, opens - td(minutes=1))["due"]
    closes = dt(2026, 6, 2, 5, 0, tzinfo=UTC)
    assert routines.due_status(conn, routine, closes - td(minutes=1))["due"]
    late = routines.due_status(conn, routine, closes)
    assert not late["due"] and late["reason"] == "outside its window", "the end doesn't"
    assert late["next_at"] == "2026-06-02T14:00:00+00:00"
    # In January Pacific is UTC-8, so the same window opens an hour later in UTC.
    assert not routines.due_status(conn, routine, dt(2026, 1, 5, 14, 30, tzinfo=UTC))["due"]
    assert routines.due_status(conn, routine, dt(2026, 1, 5, 15, 0, tzinfo=UTC))["due"]


def test_an_overnight_window_wraps_past_midnight() -> None:
    night = {"start": "22:00", "end": "06:00", "tz": "UTC"}
    assert routines.in_window(night, dt(2026, 6, 1, 23, 0, tzinfo=UTC))
    assert routines.in_window(night, dt(2026, 6, 1, 5, 59, tzinfo=UTC))
    assert not routines.in_window(night, dt(2026, 6, 1, 6, 0, tzinfo=UTC))
    noon = dt(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert routines.next_open(night, noon) == dt(2026, 6, 1, 22, 0, tzinfo=UTC)


def test_a_paused_routine_is_never_due_and_pausing_leaves_the_manifest(conn) -> None:
    routine = _scheduled(every="10m")
    before = (routine.folder / "routine.json").read_text()
    assert routines.set_paused(routine, True) and not routines.set_paused(routine, True)
    s = routines.due_status(conn, routine)
    assert s["paused"] and not s["due"] and s["next_at"] is None
    assert routines.schedule_words(s, None).startswith("Paused since ")
    assert (routine.folder / "routine.json").read_text() == before
    assert (routine.state_dir / routines.SCHEDULE_STATE).is_file()
    assert routines.set_paused(routine, False)
    assert routines.due_status(conn, routine)["due"]
    plain = _make(_manifest(name="plain"))
    with pytest.raises(routines.RoutineError, match="no schedule"):
        routines.set_paused(plain, True)


@pytest.mark.integration
def test_due_cli_lists_starts_and_records_the_heartbeat(conn, capsys) -> None:
    _scheduled(every="10m", inputs={"who": "ops"})
    _make(_manifest(name="plain"))
    assert routines.last_heartbeat() is None
    assert cli.main(["routine", "due"]) == 0
    out = capsys.readouterr().out
    assert "check: due now (Every 10 minutes)" in out and "plain" not in out
    assert routines.last_heartbeat() is not None
    assert cli.main(["routine", "due", "--json"]) == 0
    assert [d["name"] for d in json.loads(capsys.readouterr().out)["due"]] == ["check"]
    assert cli.main(["routine", "due", "--start"]) == 0
    assert "succeeded" in capsys.readouterr().out
    (row,) = routines.runs_of(conn, "check")
    assert row["started_by"] == "schedule" and json.loads(row["inputs"]) == {"who": "ops"}
    assert cli.main(["routine", "due", "--start"]) == 0
    assert "nothing is due" in capsys.readouterr().out, "the interval has not passed"
    assert len(routines.runs_of(conn, "check")) == 1
    assert cli.main(["routine", "runs", "check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["trigger"] == "scheduled"


@pytest.mark.integration
def test_due_start_prints_the_judgment_the_manager_owes(conn, capsys) -> None:
    routine = _judgment_routine()
    spec = json.loads((routine.folder / "routine.json").read_text())
    spec["schedule"] = {"every": "1h"}
    (routine.folder / "routine.json").write_text(json.dumps(spec))
    assert cli.main(["routine", "due", "--start"]) == 0
    out = capsys.readouterr().out
    assert "waits on you at the judgment step" in out and "mm routine finish" in out
    assert cli.main(["routine", "due", "--start", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"started": []}, "a waiting run holds it back"


@pytest.mark.integration
def test_a_scheduled_run_nobody_judged_is_missed_and_the_schedule_moves_on(conn, capsys) -> None:
    routine = _judgment_routine()
    spec = json.loads((routine.folder / "routine.json").read_text())
    spec["schedule"] = {"every": "10m"}
    (routine.folder / "routine.json").write_text(json.dumps(spec))
    assert cli.main(["routine", "due", "--start"]) == 0
    (first,) = routines.runs_of(conn, "check")
    assert len(wake.pending(conn)) == 1, "a scheduled run's judgment is on the manager's list"
    by_user = routines.start_run(conn, routine, started_by="app")
    routines.advance(conn, by_user["run_id"])

    def waited(minutes: int) -> None:
        stamp = (dt.now(UTC) - td(minutes=minutes)).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE routine_runs SET started_at = ?, updated_at = ? WHERE run_id IN (?, ?)",
            (stamp, stamp, first["run_id"], by_user["run_id"]),
        )
        conn.commit()

    waited(50)  # past its 10-minute interval, but a judgment gets at least an hour
    capsys.readouterr()
    assert cli.main(["routine", "due", "--start", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"started": []}
    assert routines.get_run(conn, first["run_id"])["status"] == "waiting"

    waited(61)
    assert cli.main(["routine", "due", "--start"]) == 0
    missed = routines.get_run(conn, first["run_id"])
    assert missed["status"] == "failed" and missed["error"].startswith("missed: nobody did")
    assert [s["status"] for s in routines.steps_of(missed)] == ["ok", "skipped"]
    assert routines.get_run(conn, by_user["run_id"])["status"] == "waiting", (
        "a run the user started is closed only by the manager"
    )
    open_runs = {json.loads(r["payload"])["run"] for r in wake.pending(conn)}
    assert first["run_id"] not in open_runs, "the missed one is settled"
    assert by_user["run_id"] in open_runs


@pytest.mark.integration
def test_continue_waits_for_another_run_still_running_its_scripts(conn) -> None:
    routine = _judgment_routine()
    waiting = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    other = routines.start_run(conn, routine)  # running, not yet advanced
    (Path(waiting["run_dir"]) / "sorted.json").write_text(json.dumps({"x": 1}))
    with pytest.raises(routines.RoutineBusy, match=f"run {other['run_id']} is still running"):
        routines.continue_run(conn, waiting["run_id"])
    assert routines.get_run(conn, waiting["run_id"])["status"] == "waiting"


def test_a_daily_window_counts_from_the_window_so_no_day_is_skipped(conn) -> None:
    routine = _scheduled(every="1d", between={"start": "07:00", "end": "08:00", "tz": "UTC"})
    day2 = dt(2026, 6, 2, 7, 5, tzinfo=UTC)
    for last in (dt(2026, 6, 1, 7, 58, tzinfo=UTC), dt(2026, 6, 1, 20, 0, tzinfo=UTC)):
        conn.execute("DELETE FROM routine_runs")
        _ran(conn, last)
        assert routines.due_status(conn, routine, day2)["due"], last
        assert not routines.due_status(conn, routine, day2 - td(minutes=10))["due"]
    conn.execute("DELETE FROM routine_runs")
    _ran(conn, dt(2026, 6, 2, 7, 1, tzinfo=UTC))
    status = routines.due_status(conn, routine, day2)
    assert not status["due"] and status["next_at"] == "2026-06-03T07:00:00+00:00"
    night = {"start": "22:00", "end": "06:00", "tz": "UTC"}
    assert routines.window_opened(night, dt(2026, 6, 2, 2, 0, tzinfo=UTC)) == dt(
        2026, 6, 1, 22, 0, tzinfo=UTC
    )


def test_pause_and_resume_from_the_cli(conn, capsys) -> None:
    _scheduled(every="1h", between=WINDOW)
    assert cli.main(["routine", "pause", "check"]) == 0
    assert "check is now paused" in capsys.readouterr().out
    assert cli.main(["routine", "pause", "check"]) == 0
    assert "was already paused" in capsys.readouterr().out
    assert cli.main(["routine", "show", "check"]) == 0
    assert "schedule: Every hour, 7am to 10pm Pacific. Paused since" in capsys.readouterr().out
    assert cli.main(["routine", "resume", "check"]) == 0
    assert "check is now active" in capsys.readouterr().out
    _make(_manifest(name="plain"))
    assert cli.main(["routine", "pause", "plain"]) == 1
    assert "no schedule" in capsys.readouterr().err


def test_the_schedule_reads_as_plain_words(mm_home) -> None:
    def words(**s):
        return routines.describe_schedule(routines.validate(_manifest(schedule=s))["schedule"])

    assert words(every="10m") == "Every 10 minutes"
    assert words(every="1m") == "Every minute"
    assert words(every="60m") == "Every hour"
    assert words(every="2h") == "Every 2 hours"
    assert words(every="1d") == "Every day"
    assert words(every="10m", between=WINDOW) == "Every 10 minutes, 7am to 10pm Pacific"
    berlin = {"start": "00:00", "end": "12:30", "tz": "Europe/Berlin"}
    assert words(every="1h", between=berlin) == "Every hour, midnight to 12:30pm Berlin time"
    now = dt(2026, 6, 1, 18, 13, tzinfo=UTC)  # 11:13am Pacific
    pacific = "America/Los_Angeles"
    at = dt(2026, 6, 1, 18, 27, tzinfo=UTC)
    assert routines.moment_words(at, pacific, now) == "11:27am Pacific, in 14 minutes"
    earlier = now - td(hours=3)
    assert routines.moment_words(earlier, pacific, now) == "8:13am Pacific, 3 hours ago"


def test_the_app_shows_the_schedule_and_pauses_it(app, conn) -> None:
    _scheduled(every="10m", between=WINDOW)
    page_ = _get(app, "/routines/check").body
    assert "<h2>Schedule</h2>" in page_ and "Every 10 minutes, 7am to 10pm Pacific" in page_
    assert 'data-schedule-state="active"' in page_ and 'data-schedule-action="pause"' in page_
    assert 'data-heartbeat="stale"' in page_ and "mm routine due --start" in page_
    listing = _get(app, "/routines").body
    assert "Every 10 minutes, 7am to 10pm Pacific" in listing
    assert 'data-heartbeat="stale"' in listing
    assert _post(app, "/api/routines/check/pause", {}, token=None).status == 403
    assert _post(app, "/api/routines/check/pause", {}, origin="http://evil.test").status == 403
    assert not routines.schedule_state(routines.load("check"))["paused"]
    r = _post(app, "/api/routines/check/pause", {})
    assert r.status == 200 and json.loads(r.body) == {"ok": True, "paused": True, "changed": True}
    page_ = _get(app, "/routines/check").body
    assert 'data-schedule-state="paused"' in page_ and 'data-schedule-action="resume"' in page_
    assert "Paused since" in page_ and 'data-heartbeat="stale"' not in page_
    assert json.loads(_post(app, "/api/routines/check/resume", {}).body)["paused"] is False
    routines.record_heartbeat()
    assert 'data-heartbeat="stale"' not in _get(app, "/routines/check").body
    _make(_manifest(name="plain"))
    assert _post(app, "/api/routines/plain/pause", {}).status == 400
    assert _post(app, "/api/routines/nothing/pause", {}).status == 404
    assert _post(app, "/api/routines/check/delete", {}).status == 404


@pytest.mark.integration
def test_the_history_marks_scheduled_and_manual_runs(app, conn) -> None:
    routine = _scheduled(every="10m")
    routines.advance(conn, routines.start_run(conn, routine, started_by="schedule")["run_id"])
    routines.advance(conn, routines.start_run(conn, routine, started_by="app")["run_id"])
    page_ = _get(app, "/routines/check").body
    assert 'data-started="scheduled">scheduled<' in page_
    assert 'data-started="manual">manual, from the app<' in page_
    run = routines.runs_of(conn, "check")[-1]["run_id"]
    assert 'data-started="scheduled"' in _get(app, f"/routines/check/runs/{run}").body


CRON_OR_RAW = re.compile(r"\*/\d|(^|\s)\*(\s|$)|\b\d+[smhd]\b")
#: A run id (``20261208-175758-290d``): its random hex suffix can end in "d" after digits.
RUN_ID = re.compile(r"\b\d{8}-\d{6}-[0-9a-f]{4}\b")


@pytest.mark.integration
def test_no_cron_or_raw_interval_ever_renders(app, conn, capsys) -> None:
    _make(_manifest(schedule={"every": "10m", "between": WINDOW, "inputs": {"who": "ops"}}))
    _make(_manifest(name="hourly", schedule={"every": "1h"}))
    texts = [_get(app, p).body for p in ("/routines", "/routines/check", "/routines/hourly")]
    for argv in (["routine", "list"], ["routine", "show", "check"], ["routine", "due"]):
        assert cli.main(argv) == 0
        texts.append(capsys.readouterr().out)
    routines.set_paused(routines.load("hourly"), True)
    texts.append(_get(app, "/routines").body)
    assert cli.main(["routine", "due", "--start"]) == 0
    texts.append(capsys.readouterr().out)
    texts.append(_get(app, "/routines/check").body)
    for text in texts:
        visible = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", text, flags=re.S)
        found = CRON_OR_RAW.search(RUN_ID.sub(" ", visible))
        assert found is None, f"cron-like or raw schedule text {found.group(0)!r} rendered"
        assert '"every"' not in visible
    # A run id whose random suffix ends in "d" after digits is a run id, not "290d".
    assert CRON_OR_RAW.search(RUN_ID.sub(" ", "run 20261208-175758-290d failed")) is None


# --------------------------------------------------------------------------- weekdays and "local"

WEEKDAYS = {
    "start": "07:00",
    "end": "20:00",
    "tz": "America/Los_Angeles",
    "days": ["mon", "tue", "wed", "thu", "fri"],
}


def test_a_window_on_some_weekdays_is_validated_and_written_back(mm_home) -> None:
    given = {"every": "7d", "between": {**WEEKDAYS, "days": ["fri", "mon"]}}
    m = routines.validate(_manifest(schedule=given))
    assert m["schedule"]["between"]["days"] == ["mon", "fri"], "kept in weekday order"
    assert routines.to_spec(m)["schedule"]["between"]["days"] == ["mon", "fri"]
    for bad in ([], ["monday"], "mon", ["mon", "mon"]):
        text = _refused(_manifest(schedule={"every": "1d", "between": {**WEEKDAYS, "days": bad}}))
        assert "schedule.between.days" in text, bad
    assert routines.describe_schedule(m["schedule"]) == (
        "Every 7 days, Monday and Friday, 7am to 8pm Pacific"
    )
    weekdays = routines.validate(_manifest(schedule={"every": "7d", "between": WEEKDAYS}))
    assert routines.describe_schedule(weekdays["schedule"]).startswith(
        "Every 7 days, Monday to Friday, 7am to 8pm"
    )


def test_a_local_window_takes_this_machines_zone_and_stays_local_on_disk(
    mm_home, monkeypatch
) -> None:
    monkeypatch.setenv("TZ", "Europe/Berlin")
    given = {"every": "1d", "between": {"start": "07:00", "end": "09:00", "tz": "local"}}
    m = routines.validate(_manifest(schedule=given))
    assert m["schedule"]["between"]["tz"] == "Europe/Berlin"
    assert routines.to_spec(m)["schedule"] == given, "never frozen to one machine's zone"
    assert "Berlin time (this machine's time)" in routines.describe_schedule(m["schedule"])
    monkeypatch.setenv("TZ", "Not/AZone")
    assert routines.local_zone() != "Not/AZone"


def test_a_weekday_window_is_shut_at_the_weekend() -> None:
    pacific = WEEKDAYS
    saturday_8am = dt(2026, 12, 12, 16, 0, tzinfo=UTC)
    assert not routines.in_window(pacific, saturday_8am)
    assert routines.in_window(pacific, dt(2026, 12, 11, 16, 0, tzinfo=UTC)), "Friday 8am"
    # From Saturday morning the window next opens on Monday at 7am Pacific.
    assert routines.next_open(pacific, saturday_8am) == dt(2026, 12, 14, 15, 0, tzinfo=UTC)
    night = {"start": "22:00", "end": "06:00", "tz": "UTC", "days": ["fri"]}
    assert routines.in_window(night, dt(2026, 12, 12, 3, 0, tzinfo=UTC)), "Friday's night"
    assert not routines.in_window(night, dt(2026, 12, 13, 3, 0, tzinfo=UTC)), "Saturday's"


def test_a_weekly_routine_missed_on_monday_runs_later_and_is_due_again_on_monday(conn) -> None:
    routine = _scheduled(every="7d", between=WEEKDAYS)
    monday_7am = dt(2026, 12, 7, 15, 0, tzinfo=UTC)
    tuesday_10am = dt(2026, 12, 8, 18, 0, tzinfo=UTC)
    assert routines.due_status(conn, routine, monday_7am)["due"]
    # No session ran on Monday: the first heartbeat on Tuesday builds it.
    assert routines.due_status(conn, routine, tuesday_10am)["due"]
    _ran(conn, tuesday_10am, by="schedule")
    status = routines.due_status(conn, routine, tuesday_10am + td(days=1))
    assert not status["due"]
    assert status["next_at"] == "2026-12-14T15:00:00+00:00", "next Monday, not next Tuesday"
    assert routines.due_status(conn, routine, dt(2026, 12, 14, 15, 1, tzinfo=UTC))["due"]
    assert not routines.due_status(conn, routine, dt(2026, 12, 13, 18, 0, tzinfo=UTC))["due"]


@pytest.mark.integration
def test_a_step_can_run_this_same_middle_manager_on_this_same_home(conn) -> None:
    probe = (
        "import json, os, pathlib, subprocess, sys\n"
        "out = subprocess.run([sys.executable, '-m', 'middle_manager', 'watermark', 'set',"
        " 'probe', '2026-12-07T00:00:00Z'], capture_output=True, text=True)\n"
        "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps({'summary': "
        "out.stdout + out.stderr, 'items': [], 'home': os.environ['MM_HOME']}))\n"
    )
    routine = _make(_manifest(shipped=True), {"scripts/collect.py": probe})
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["status"] == "succeeded", row["error"]
    out = routines.output_of(row)
    assert out["home"] == str(routines.routines_dir().parent)
    assert conn.execute("SELECT watermark FROM watermarks WHERE key = 'probe'").fetchone()


@pytest.mark.integration
def test_a_users_own_routine_keeps_the_environment_it_always_had(conn) -> None:
    """Only a shipped routine's steps get MM_HOME and a PYTHONPATH naming this Middle Manager."""
    probe = (
        "import json, os, pathlib\n"
        "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps({'summary': 'ok', "
        "'items': [], 'env': sorted(k for k in os.environ if k in ('MM_HOME', 'PYTHONPATH'))}))\n"
    )
    routine = _make(_manifest(), {"scripts/collect.py": probe})
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["status"] == "succeeded", row["error"]
    assert routines.output_of(row)["env"] == []


# --------------------------------------------------------------------------- one week, built once


def _la(y, mo, d, h=0, mi=0):
    from zoneinfo import ZoneInfo

    return dt(y, mo, d, h, mi, tzinfo=ZoneInfo("America/Los_Angeles")).astimezone(UTC)


def _weekly(conn):
    return _make(_manifest(schedule={"every": "7d", "between": WEEKDAYS}))


def _ran_at(conn, at, *, period=None, name="check"):
    stamp = at.isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO routine_runs (routine, run_id, started_by, started_at, updated_at, status, "
        "steps, inputs, run_dir, period) VALUES (?, ?, 'cli', ?, ?, 'succeeded', '[]', '{}', "
        "'/x', ?)",
        (name, at.strftime("%Y%m%d-%H%M%S") + "-abce", stamp, stamp, period),
    )
    conn.commit()


def test_the_week_a_run_builds_has_one_definition() -> None:
    from datetime import date

    days = WEEKDAYS["days"]
    for today, week in [
        (date(2026, 12, 7), "2026-12-07"),  # Monday
        (date(2026, 12, 11), "2026-12-07"),  # Friday
        (date(2026, 12, 12), "2026-12-14"),  # Saturday: the week ahead
        (date(2026, 12, 13), "2026-12-14"),
        (date(2027, 1, 2), "2027-01-04"),
    ]:
        assert routines.week_start(days, today).isoformat() == week, today
    assert routines.week_start(["mon", "thu"], date(2026, 12, 8)).isoformat() == "2026-12-07"
    assert routines.week_start(["mon", "thu"], date(2026, 12, 11)).isoformat() == "2026-12-14"
    schedule = routines.validate(_manifest(schedule={"every": "7d", "between": WEEKDAYS}))
    assert routines.period_of(schedule["schedule"], _la(2026, 12, 14, 6, 30)) == "2026-12-14"
    assert (
        routines.period_of({"every": "1d", "seconds": 86400, "between": None}, _la(2026, 12, 14))
        is None
    )


@pytest.mark.parametrize(
    "by_hand",
    [_la(2026, 12, 12, 10, 0), _la(2026, 12, 13, 23, 0), _la(2026, 12, 14, 6, 30)],
    ids=["saturday", "sunday night", "monday before seven"],
)
def test_a_week_built_by_hand_is_not_built_again_on_monday(conn, by_hand) -> None:
    routine = _weekly(conn)
    _ran_at(conn, by_hand)
    assert not routines.due_status(conn, routine, _la(2026, 12, 14, 7, 0))["due"]
    assert routines.due_status(conn, routine, _la(2026, 12, 21, 7, 0))["due"]


def test_a_run_for_another_week_leaves_this_week_due(conn) -> None:
    routine = _weekly(conn)
    _ran_at(conn, _la(2026, 12, 9, 10, 0), period="2026-11-30")  # last week, asked for by name
    assert routines.due_status(conn, routine, _la(2026, 12, 9, 10, 5))["due"]
    _ran_at(conn, _la(2026, 12, 9, 10, 10))
    status = routines.due_status(conn, routine, _la(2026, 12, 9, 11, 0))
    assert not status["due"] and status["next_at"] == _la(2026, 12, 14, 7, 0).isoformat()


def test_the_monday_after_the_clocks_go_forward_is_on_time(conn) -> None:
    routine = _weekly(conn)
    _ran_at(conn, _la(2026, 3, 2, 7, 0))
    assert not routines.due_status(conn, routine, _la(2026, 3, 9, 6, 59))["due"]
    assert routines.due_status(conn, routine, _la(2026, 3, 9, 7, 0))["due"]


@pytest.mark.integration
def test_a_script_records_the_week_it_built(conn) -> None:
    script = _WRITE.format(out='{"summary": "ok", "items": [], "period": "2026-11-30"}')
    routine = _make(
        _manifest(schedule={"every": "7d", "between": WEEKDAYS}), {"scripts/collect.py": script}
    )
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["status"] == "succeeded" and row["period"] == "2026-11-30"


@pytest.mark.integration
def test_a_step_reads_the_week_its_run_builds(conn) -> None:
    probe = (
        "import json, os, pathlib\n"
        "pathlib.Path(os.environ['MM_STEP_OUTPUT']).write_text(json.dumps({'summary': "
        "os.environ.get('MM_PERIOD', 'none'), 'items': []}))\n"
    )
    routine = _make(
        _manifest(schedule={"every": "7d", "between": WEEKDAYS}), {"scripts/collect.py": probe}
    )
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["summary"] == routines.period_of(routine.manifest["schedule"], dt.now(UTC))


@pytest.mark.integration
@pytest.mark.parametrize("schedule", [{"every": "10m"}, {"every": "7d", "between": WEEKDAYS}])
def test_two_heartbeats_that_both_found_it_due_start_it_once(conn, schedule) -> None:
    judged = _manifest(schedule=schedule)
    judged["steps"] = [
        *judged["steps"],
        {"id": "judge", "type": "judgment", "input": "collect.json", "output": "j.json",
         "prompt": "Judge it."},
    ]  # fmt: skip
    _make(judged)
    now = _la(2026, 12, 9, 10, 0)
    first, second = routines.due_now(conn, now), routines.due_now(conn, now)
    assert first and first[0]["slot"] == second[0]["slot"]
    real = routines.due_now
    try:
        routines.due_now = lambda conn, now=None: first
        a = routines.start_due(conn, now)
        routines.due_now = lambda conn, now=None: second
        b = routines.start_due(conn, now)
    finally:
        routines.due_now = real
    assert a[0]["row"]["status"] == "waiting" and b == []
    assert routines.run_count(conn, "check") == 1
    with pytest.raises(routines.SlotTaken):
        routines.start_run(
            conn, routines.load("check"), started_by="schedule", slot=first[0]["slot"]
        )
    assert not list((routines.routines_dir() / "check" / "runs").iterdir())[1:], "no folder left"


@pytest.mark.integration
def test_a_run_folder_is_private_whatever_the_umask(conn) -> None:
    import os

    old = os.umask(0o002)
    try:
        routine = _make()
        row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    finally:
        os.umask(old)
    run_dir = Path(row["run_dir"])
    assert run_dir.stat().st_mode & 0o777 == 0o700
    modes = {
        p.relative_to(run_dir).as_posix(): p.stat().st_mode & 0o777 for p in run_dir.rglob("*")
    }
    assert modes and all(
        m == (0o700 if (run_dir / p).is_dir() else 0o600) for p, m in modes.items()
    ), modes


def test_forty_five_hours_is_not_one_day() -> None:
    now = dt(2026, 12, 12, 18, 0, tzinfo=UTC)
    assert routines.relative_words(now + td(hours=45), now) == "in 45 hours"
    assert routines.relative_words(now + td(hours=50), now) == "in 2 days"
    assert routines.relative_words(now - td(hours=30), now) == "30 hours ago"


def test_an_empty_default_survives_being_written_back(mm_home) -> None:
    spec = _manifest(inputs=[{"name": "week_of", "type": "string", "default": ""}])
    spec["schedule"] = {"every": "1h"}
    routine = routines.scaffold("blank", "Blank", "Blank.", spec)
    assert routines.load("blank").manifest["inputs"][0]["default"] == ""
    assert json.loads((routine.folder / "routine.json").read_text())["inputs"][0]["default"] == ""


def test_an_older_database_gains_the_week_and_the_slot_of_a_run(mm_home) -> None:
    from middle_manager.state import db

    conn = init_db()
    # Schema 35's routine_runs, as main wrote it, holding one finished run.
    conn.executescript(
        """
        DROP TABLE routine_runs;
        CREATE TABLE routine_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, routine TEXT NOT NULL,
            run_id TEXT NOT NULL UNIQUE, started_by TEXT NOT NULL DEFAULT 'cli',
            started_at TEXT NOT NULL, finished_at TEXT, updated_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running', duration_s REAL,
            steps TEXT NOT NULL DEFAULT '[]', current_step INTEGER NOT NULL DEFAULT 0,
            inputs TEXT NOT NULL DEFAULT '{}', tokens INTEGER, cost REAL, model TEXT,
            summary TEXT, output_path TEXT, run_dir TEXT NOT NULL, error TEXT,
            request_id INTEGER
        );
        CREATE INDEX routine_runs_by_routine ON routine_runs (routine, started_at);
        INSERT INTO routine_runs (routine, run_id, started_at, updated_at, status, run_dir)
        VALUES ('hello', '20261130-070000-abcd', '2026-11-30T15:00:00+00:00',
                '2026-11-30T15:00:01+00:00', 'succeeded', '/runs/x');
        PRAGMA user_version = 35;
        """
    )
    conn.close()
    migrated = init_db()
    cols = {r[1] for r in migrated.execute("PRAGMA table_info(routine_runs)")}
    assert {"period", "slot"} <= cols and db.schema_version(migrated) == db.SCHEMA_VERSION
    kept = migrated.execute("SELECT run_id, status, period, slot FROM routine_runs").fetchall()
    assert [tuple(r) for r in kept] == [("20261130-070000-abcd", "succeeded", None, None)]
    index = migrated.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'routine_runs_slot'"
    ).fetchone()
    assert "UNIQUE" in index[0] and "slot IS NOT NULL" in index[0]
