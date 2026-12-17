"""Every page mm hands the user comes with its desktop app link, after the browser URL."""

from __future__ import annotations

import json

import pytest

from middle_manager import cli
from middle_manager.command_center import server
from middle_manager.config import app_policy
from middle_manager.state import init_db
from test_maps import _spec
from test_routines import _scheduled

BRIEF = "# Brief\n\n## Where it stands\n\nOn track.\n"


@pytest.fixture
def base(mm_home) -> str:
    init_db()
    return server.url(app_policy().port).rstrip("/")


def _lines(out: str, base: str, path: str, indent: str = "") -> None:
    """The browser line exactly as before, and the app's link on the very next line."""
    lines = out.splitlines()
    at = lines.index(f"{indent}show the user: {base}{path}")
    assert lines[at + 1] == f"{indent}in the desktop app: middle-manager:/{path}"
    # A script that takes the first "show the user:" line still gets the browser URL.
    first = next(
        line.split("show the user:", 1)[1].strip() for line in lines if "show the user:" in line
    )
    assert first == f"{base}{path}"


def test_an_app_link_is_the_path_on_the_middle_manager_scheme() -> None:
    assert server.app_link("/documents/brief") == "middle-manager://documents/brief"
    assert server.app_link("/maps/launch#node=api") == "middle-manager://maps/launch#node=api"
    assert server.app_link("/#card=ship-it") == "middle-manager://#card=ship-it"
    assert server.app_link("/") == "middle-manager://"
    assert server.app_link("proposals/plan") == "middle-manager://proposals/plan"
    said = server.show_the_user("http://127.0.0.1:7717/", "/documents/brief")
    assert said == (
        "show the user: http://127.0.0.1:7717/documents/brief\n"
        "in the desktop app: middle-manager://documents/brief"
    )


def test_doc_add_prints_the_app_link_after_the_browser_url(base, tmp_path, capsys) -> None:
    f = tmp_path / "brief.md"
    f.write_text(BRIEF)
    args = ["doc", "add", "--key", "brief", "--title", "Brief", "--file", str(f)]
    assert cli.main([*args, "--kind", "document"]) == 0
    _lines(capsys.readouterr().out, base, "/documents/brief")
    assert cli.main(["doc", "add", "--key", "plan", "--title", "Plan", "--file", str(f)]) == 0
    _lines(capsys.readouterr().out, base, "/proposals/plan")


def test_map_add_and_show_print_the_app_link(base, tmp_path, capsys) -> None:
    path = tmp_path / "map.json"
    path.write_text(json.dumps(_spec()))
    assert cli.main(["map", "add", "--file", str(path)]) == 0
    _lines(capsys.readouterr().out, base, "/maps/launch")
    assert cli.main(["map", "show", "launch"]) == 0
    _lines(capsys.readouterr().out, base, "/maps/launch")


def test_card_add_prints_where_the_card_opens(base, capsys) -> None:
    args = ["card", "add", "--key", "guides", "--title", "Require a sign-in?", "--recommend", "yes"]
    args += ["--option", "yes|Yes|Two apps change", "--option", "no|No|Nothing changes"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "card guides added" in out
    _lines(out, base, "/#card=guides")


def test_routine_commands_print_the_app_link(base, capsys) -> None:
    assert cli.main(["routine", "new", "digest", "--title", "Digest", "--goal", "Sum up."]) == 0
    _lines(capsys.readouterr().out, base, "/routines/digest")
    _scheduled(every="10m")
    for argv in (["routine", "show", "check"], ["routine", "pause", "check"]):
        assert cli.main(argv) == 0
        _lines(capsys.readouterr().out, base, "/routines/check")


@pytest.mark.integration
def test_routine_due_start_prints_the_app_link_under_each_run(base, capsys) -> None:
    _scheduled(every="10m")
    assert cli.main(["routine", "due", "--start"]) == 0
    out = capsys.readouterr().out
    assert "check (" in out and "succeeded" in out
    _lines(out, base, "/routines/check", indent="  ")


def test_status_names_the_app_link_beside_the_command_center_url(mm_home, monkeypatch) -> None:
    from middle_manager import config

    monkeypatch.delenv(config.APP_SWITCH_ENV, raising=False)
    line = cli._status_app_line({"app_url": "http://127.0.0.1:7717/"})
    assert line == "app:     http://127.0.0.1:7717/ (desktop app: middle-manager://)"
    # Nothing answering: no link of either kind.
    assert "middle-manager://" not in cli._status_app_line(None)
