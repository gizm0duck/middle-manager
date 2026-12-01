"""Routines: the manifest's refusals, running, judgment, history, offers, views and the pages."""

from __future__ import annotations

import json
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


def test_an_output_missing_a_declared_field_fails(conn) -> None:
    routine = _make(scripts={"scripts/collect.py": _WRITE.format(out='{"summary": "ok"}')})
    row = routines.advance(conn, routines.start_run(conn, routine)["run_id"])
    assert row["status"] == "failed" and "no 'items'" in row["error"]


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
    assert wake.pending(conn) == [], "a run the manager started itself raises no wake"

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
    assert (row["tokens"], row["cost"], row["model"]) == (1200, 0.002, "small-one")
    assert routines.output_of(row)["items"] == [{"name": "b"}]
    assert [s["status"] for s in routines.steps_of(row)] == ["ok", "ok"]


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
    assert _post(app, "/api/routines/check/run", {}, cookie=None).status == 403
    assert _post(app, "/api/routines/check/run", {}, origin="http://evil.test").status == 403
    assert routines.runs_of(conn, "check") == []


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


def test_the_nav_badge_counts_waiting_and_newly_failed_runs(app, conn) -> None:
    _judgment_routine()
    routines.advance(conn, routines.start_run(conn, routines.load("check"))["run_id"])
    body = _get(app, "/replies").body
    assert 'Routines <span class="cc-badge" aria-label="1 open">1</span>' in body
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


# --------------------------------------------------------------------------- the skill


def test_the_routines_skill_is_laid_out_like_the_others() -> None:
    root = Path(__file__).resolve().parents[1]
    skill = root / ".agents" / "skills" / "routines" / "SKILL.md"
    text = skill.read_text()
    assert text.startswith("---\nname: routines\n") and "description:" in text
    link = root / ".claude" / "skills" / "routines"
    assert link.is_symlink() and str(link.readlink()) == "../../.agents/skills/routines"
    for phrase in ("mm routine suggest", "never", "cheapest", "mm routine finish"):
        assert phrase in text
