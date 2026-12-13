"""Maps: the spec's refusals, the layout, revisions, decisions, comments and the pages."""

from __future__ import annotations

import copy
import json
import re

import pytest

from middle_manager import cli, deck
from middle_manager.command_center import demo, maps, maps_page, pages, server, wake
from middle_manager.state import init_db, store
from test_command_center import TOKEN, _get, _post

HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'


@pytest.fixture
def conn(mm_home):
    return init_db()


@pytest.fixture
def app(conn):
    return server.App(port=7717, token=TOKEN, supervisor_up=lambda: True)


def _spec(**over) -> dict:
    spec = {
        "key": "launch",
        "title": "The launch waits on one check",
        "summary": ["The check blocks it.", "Everything else is done."],
        "statuses": [
            {"id": "done", "label": "Done", "icon": "✓", "tone": "good"},
            {"id": "todo", "label": "To do", "icon": "·", "tone": "todo"},
        ],
        "lanes": [
            {"id": "a", "title": "Front", "sub": "what people see"},
            {"id": "b", "title": "Back", "sub": ""},
        ],
        "nodes": [
            {"id": "ui", "lane": "a", "title": "Button", "status": "done", "owners": ["Ana"]},
            {"id": "api", "lane": "b", "title": "Endpoint", "status": "done"},
            {"id": "check", "lane": "b", "title": "Check", "status": "todo"},
        ],
        "edges": [
            {"from": "ui", "to": "api", "reason": "calls", "kind": "flow"},
            {"from": "api", "to": "check", "reason": "asks", "kind": "blocks"},
        ],
        "walks": [
            {"id": "w", "label": "Follow it", "path": ["ui", "api", "check"], "mode": "path"}
        ],
        "not_verified": ["The estimate."],
        "sources": [{"label": "Design", "url": "https://example.test/design"}],
    }
    spec.update(over)
    return spec


def _decision_node() -> dict:
    return {
        "id": "rollout",
        "lane": "a",
        "title": "Rollout",
        "status": "todo",
        "desc": "How it reaches everyone.",
        "decision": {
            "question": "All at once or ramp up?",
            "options": [
                {"value": "all", "label": "All at once"},
                {"value": "ramp", "label": "Ramp", "description": "A few days apart"},
            ],
            "recommend": "ramp",
        },
    }


def _refused(spec: dict) -> str:
    with pytest.raises(maps.MapError) as err:
        maps.validate(spec)
    return str(err.value)


# --------------------------------------------------------------------------- validation


def test_a_good_spec_validates_and_keeps_its_parts() -> None:
    out = maps.validate(_spec())
    assert [n["id"] for n in out["nodes"]] == ["ui", "api", "check"]
    assert out["walks"][0]["mode"] == "path" and out["sources"][0]["url"].startswith("https://")


def _with_node(**over) -> dict:
    spec = _spec()
    spec["nodes"][0] = {**spec["nodes"][0], **over}
    return spec


@pytest.mark.parametrize(
    ("spec", "says"),
    [
        (_with_node(lane="nowhere"), "lane 'nowhere', which is not one of the lanes"),
        (_with_node(status="shipped"), "status 'shipped', which is not one of the statuses"),
        (_with_node(title="x" * 27), "the limit is 26 so it fits its box"),
        (_with_node(sub="y" * 40), "the limit is 34 so it fits its box"),
        (_with_node(links=[{"label": "a", "url": "javascript:alert(1)"}]), "must start with https"),
        (_with_node(links=[{"label": "a", "url": "http://example.test"}]), "must start with https"),
        (_with_node(links=[{"label": "a", "url": "//evil.test/x"}]), "must start with https"),
        (_with_node(colour="red"), "unknown field(s) colour"),
        (_with_node(id="ui two"), "must be a short id"),
        (_with_node(row=-1), "row must be a whole number"),
    ],
)
def test_node_refusals_say_what_is_wrong(spec, says) -> None:
    assert says in _refused(spec)


def test_every_structural_refusal() -> None:
    spec = _spec()
    spec["edges"].append({"from": "ui", "to": "ghost", "reason": "x", "kind": "flow"})
    assert "points at 'ghost', which is not a node" in _refused(spec)

    spec = _spec()
    spec["nodes"].append({"id": "ui", "lane": "a", "title": "Again", "status": "done"})
    assert "nodes has the id 'ui' more than once" in _refused(spec)

    spec = _spec(lanes=[{"id": "a", "title": "A"}, {"id": "a", "title": "B"}])
    assert "lanes has the id 'a' more than once" in _refused(spec)

    spec = _spec(walks=[{"id": "w", "label": "W", "path": ["ui", "ghost"], "mode": "spotlight"}])
    assert "goes through 'ghost', which is not a node" in _refused(spec)

    spec = _spec(walks=[{"id": "w", "label": "W", "path": ["ui", "check"], "mode": "path"}])
    assert "no edge joins them" in _refused(spec)

    spec = _spec()
    spec["edges"][0]["kind"] = "maybe"
    assert "must be one of flow, feeds, blocks, decides" in _refused(spec)

    spec = _spec()
    spec["edges"][0]["reason"] = ""
    assert "reason is required" in _refused(spec)

    spec = _spec()
    spec["statuses"][0]["tone"] = "#ff0000"
    assert "tone '#ff0000' must be one of good" in _refused(spec)

    spec = _spec(sources=[{"label": "x", "url": "ftp://example.test"}])
    assert "sources[0].url" in _refused(spec)

    spec = _spec()
    spec["nodes"][1]["row"] = 0
    spec["nodes"][2]["row"] = 0
    assert "boxes cannot overlap" in _refused(spec)

    spec = _spec(title="")
    assert "title is required" in _refused(spec)

    spec = _spec(key="no spaces")
    assert "key 'no spaces'" in _refused(spec)

    spec = _spec(summary=["a", "b", "c", "d", "e"])
    assert "keep it to 4 or fewer" in _refused(spec)

    node = _decision_node()
    node["decision"]["recommend"] = "never"
    spec = _spec()
    spec["nodes"].append(node)
    assert "recommend 'never' must be one of its option values" in _refused(spec)

    node = _decision_node()
    node["decision"]["options"] = node["decision"]["options"][:1]
    spec = _spec()
    spec["nodes"].append(node)
    assert "needs 2-4 options" in _refused(spec)


def test_every_problem_is_reported_at_once() -> None:
    spec = _with_node(lane="nowhere", status="shipped")
    with pytest.raises(maps.MapError) as err:
        maps.validate(spec)
    assert len(err.value.problems) == 2 and str(err.value).startswith("the map has problems")


def test_in_app_and_https_links_are_the_only_ones_allowed() -> None:
    assert maps.safe_url("https://example.test/a?b=c#d")
    assert maps.safe_url("/maps/other#node=x") and maps.safe_url("/#card=k")
    for bad in (
        "http://x.test",
        "javascript:x",
        "//x.test",
        "/\\x.test",
        "data:text/html,x",
        "https://x.test/a b",
        "",
        "https://",
    ):
        assert not maps.safe_url(bad), bad


# --------------------------------------------------------------------------- layout


def test_auto_layout_never_overlaps_and_follows_dependencies() -> None:
    lanes = [{"id": f"l{i}", "title": f"Lane {i}"} for i in range(4)]
    nodes, edges = [], []
    for i in range(36):
        nodes.append({"id": f"n{i}", "lane": f"l{i % 4}", "title": f"N{i}", "status": "done"})
        if i:
            edges.append({"from": f"n{(i * 7) % i}", "to": f"n{i}", "reason": "r", "kind": "feeds"})
    nodes[5]["row"] = 0  # an explicit row is kept and never shared
    spec = maps.validate(_spec(lanes=lanes, nodes=nodes, edges=edges, walks=[]))
    rows = maps.layout(spec)
    spots = [(n["lane"], rows[n["id"]]) for n in spec["nodes"]]
    assert len(spots) == len(set(spots)) == 36
    assert rows["n5"] == 0


def test_within_a_lane_what_others_depend_on_comes_first() -> None:
    spec = _spec(
        lanes=[{"id": "a", "title": "Only"}],
        nodes=[
            {"id": "last", "lane": "a", "title": "Last", "status": "done"},
            {"id": "mid", "lane": "a", "title": "Mid", "status": "done"},
            {"id": "first", "lane": "a", "title": "First", "status": "done"},
        ],
        edges=[
            {"from": "first", "to": "mid", "reason": "r", "kind": "flow"},
            {"from": "mid", "to": "last", "reason": "r", "kind": "flow"},
            {"from": "last", "to": "first", "reason": "a cycle", "kind": "feeds"},
        ],
        walks=[],
    )
    rows = maps.layout(maps.validate(spec))
    assert sorted(rows.values()) == [0, 1, 2]
    assert rows["mid"] == rows["first"] + 1


# --------------------------------------------------------------------------- revisions


def test_a_revision_keeps_the_old_spec_and_marks_what_changed(conn) -> None:
    row, changed, _ = maps.add(conn, _spec())
    assert row["revision"] == 1 and set(changed) == {"ui", "api", "check"}
    assert maps.changed_since_viewed(row) == set()  # never opened: nothing is "changed" yet
    maps.mark_viewed(conn, "launch")

    spec = _spec()
    spec["nodes"][2]["status"] = "done"
    spec["nodes"][0]["desc"] = "Now with a description."
    row, changed, _ = maps.add(conn, spec)
    assert row["revision"] == 2 and set(changed) == {"ui", "check"}
    assert maps.changed_since_viewed(row) == {"ui", "check"}
    old = maps.revision_spec(conn, row, 1)
    assert old["nodes"][2]["status"] == "todo"

    spec = copy.deepcopy(spec)
    spec["nodes"] = spec["nodes"][:2]
    spec["edges"] = spec["edges"][:1]
    spec["walks"] = []
    row, changed, _ = maps.add(conn, spec)
    # The edge to the removed node went away, so the endpoint changed too.
    assert changed == ["api"]
    assert maps.removed_since_viewed(conn, row) == ["Check"]
    maps.mark_viewed(conn, "launch")
    row = maps.get(conn, "launch")
    assert maps.changed_since_viewed(row) == set() and not maps.needs_attention(conn, row)


def test_the_cli_adds_revises_shows_and_refuses(conn, tmp_path, capsys) -> None:
    path = tmp_path / "map.json"
    path.write_text(json.dumps(_spec()))
    assert cli.main(["map", "add", "--file", str(path)]) == 0
    out = capsys.readouterr().out
    assert "map launch added: 3 node(s), 2 edge(s), 0 decision(s)" in out
    assert "/maps/launch" in out
    spec = _spec()
    spec["nodes"][1]["status"] = "todo"
    path.write_text(json.dumps(spec))
    assert cli.main(["map", "add", "--file", str(path)]) == 0
    assert "changed: Endpoint" in capsys.readouterr().out
    assert cli.main(["map", "show", "launch", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["revision"] == 2 and set(shown["rows"]) == {"ui", "api", "check"}
    assert cli.main(["map", "list"]) == 0
    assert "launch r2 (not opened yet" in capsys.readouterr().out
    path.write_text(json.dumps(_with_node(lane="nowhere")))
    assert cli.main(["map", "add", "--file", str(path)]) == 1
    assert "not one of the lanes" in capsys.readouterr().err
    path.write_text("{not json")
    assert cli.main(["map", "add", "--file", str(path)]) == 1
    assert "is not valid JSON" in capsys.readouterr().err


# --------------------------------------------------------------------------- decisions


def test_a_decision_node_is_a_deck_card_that_links_back(conn) -> None:
    spec = _spec()
    spec["nodes"].append(_decision_node())
    maps.add(conn, spec)
    card = deck.find(conn, "map:launch:rollout")
    assert card is not None and card.kind == "decision"
    assert card.title == "All at once or ramp up?"
    assert next(o for o in card.options if o.recommended).value == "ramp"
    assert 'href="/maps/launch#node=rollout"' in card.body
    assert maps.attention_count(conn) == 1

    # Revising with the same decision does not bump the card.
    maps.add(conn, spec)
    assert deck.find(conn, "map:launch:rollout").revision == 1

    _, outcome, next_step = deck.answer(conn, "map:launch:rollout", action="answer", value="ramp")
    assert outcome.decision_id and "revise the map with `mm map add`" in next_step
    row = maps.get(conn, "launch")
    assert maps.open_decisions(conn, row) == 0

    # An answered decision is never asked again, and a revision says so.
    _, _, notes = maps.add(conn, spec)
    assert any("already answered" in n for n in notes)
    assert deck.find(conn, "map:launch:rollout") is None


def test_a_decision_answered_in_the_browser_and_one_that_leaves_the_map(app, conn) -> None:
    spec = _spec()
    spec["nodes"].append(_decision_node())
    maps.add(conn, spec)
    response = _post(
        app, "/api/deck/answer", {"key": "map:launch:rollout", "action": "answer", "value": "all"}
    )
    assert json.loads(response.body)["ok"]
    page = _get(app, "/maps/launch").body
    assert '"status": "answered"' in page and '"said": "All at once"' in page

    spec["key"] = "other"
    maps.add(conn, spec)
    spec["nodes"] = spec["nodes"][:3]
    _, _, notes = maps.add(conn, spec)
    assert any("withdrawn" in n for n in notes)
    assert deck.find(conn, "map:other:rollout") is None


# --------------------------------------------------------------------------- comments


def test_a_comment_from_the_browser_wakes_the_manager_and_resolves(app, conn, capsys) -> None:
    maps.add(conn, _spec())
    response = _post(app, "/api/maps/launch/comment", {"node": "check", "body": "Why blocked?"})
    data = json.loads(response.body)
    assert data["ok"]
    event = conn.execute("SELECT * FROM events WHERE kind = 'app_map_comment'").fetchone()
    assert json.loads(event["payload"])["node"] == "check"
    assert "app_map_comment" in store.ACTIONABLE_KINDS and wake.MAP_COMMENT in wake.KINDS
    (req,) = wake.pending(conn)
    assert req["ack"] == f'mm map resolve launch {data["comment"]} --note "<your reply>"'
    assert "/maps/launch#node=check" in req["summary"]

    assert cli.main(["map", "comments", "launch", "--unread"]) == 0
    out = capsys.readouterr().out
    assert "Why blocked?" in out and "/maps/launch#node=check" in out
    assert cli.main(["map", "comments", "launch", "--unread"]) == 0
    assert "no new comments" in capsys.readouterr().out
    assert cli.main(["map", "resolve", "launch", str(data["comment"]), "--note", "It waits."]) == 0
    assert wake.pending(conn) == []
    assert '"reply": "It waits."' in _get(app, "/maps/launch").body

    for bad in ({"node": "ghost", "body": "x"}, {"node": "check", "body": "  "}):
        assert _post(app, "/api/maps/launch/comment", bad).status == 409
    no_token = _post(app, "/api/maps/launch/comment", {"node": "check", "body": "x"}, token=None)
    assert no_token.status == 403
    assert wake.is_checkin(["map", "comments", "launch"])


# --------------------------------------------------------------------------- pages


def _hostile_spec() -> dict:
    spec = _spec(title=HOSTILE[:140], summary=[HOSTILE, "</script><b>x</b>"])
    spec["lanes"][0]["title"] = "<b>lane</b>"
    spec["nodes"][0].update(
        title="<i>t</i>",
        desc=HOSTILE,
        owners=["<u>o</u>"],
        links=[{"label": HOSTILE[:80], "url": 'https://example.test/?q=<x>&y="1"'}],
        evidence=HOSTILE,
    )
    spec["edges"][0]["reason"] = "<svg onload=x>"
    spec["walks"][0]["label"] = "<b>w</b>"
    spec["statuses"][0]["label"] = "<b>s</b>"
    spec["not_verified"] = [HOSTILE]
    spec["sources"] = [{"label": HOSTILE[:120]}]
    return spec


def test_pages_escape_everything_from_the_spec(app, conn) -> None:
    maps.add(conn, _hostile_spec())
    for path in ("/maps", "/maps/launch"):
        response = _get(app, path)
        assert response.status == 200
        body = response.body
        assert "<script>alert" not in body and "<img src=x" not in body, path
        assert "<i>t</i>" not in body and "<b>lane</b>" not in body and "<u>o</u>" not in body
        assert "<svg onload" not in body and "<b>w</b>" not in body and "<b>s</b>" not in body
    page = _get(app, "/maps/launch").body
    data = re.search(r'<script type="application/json" id="mp-data">(.*?)</script>', page, re.S)
    assert data is not None and "</script" not in data.group(1) and "<" not in data.group(1)
    parsed = json.loads(data.group(1))
    assert parsed["nodes"][0]["desc"] == HOSTILE  # intact, set as text by the page
    # The drawing never builds HTML from spec strings.
    assert "innerHTML" not in page


def test_a_decision_is_answered_from_the_map_the_same_way_as_on_the_desk(app, conn) -> None:
    spec = _spec()
    spec["nodes"].append(_decision_node())
    maps.add(conn, spec)
    body = _get(app, "/maps/launch").body
    data = re.search(r'id="mp-data">(.*?)</script>', body, re.S)
    parsed = json.loads(data.group(1))
    assert parsed["answerUrl"] == "/api/deck/answer"
    node = next(n for n in parsed["nodes"] if n["id"] == "rollout")
    option = node["decision"]["options"][0]["value"]
    _, outcome, _, _ = pages.answer_card(conn, node["card"]["key"], action="answer", value=option)
    assert outcome.answer == option
    after = _get(app, "/maps/launch").body
    card = json.loads(re.search(r'id="mp-data">(.*?)</script>', after, re.S).group(1))
    assert next(n for n in card["nodes"] if n["id"] == "rollout")["card"]["status"] == "answered"


def test_a_copy_of_a_map_cannot_send_an_answer() -> None:
    spec = maps.validate(_spec())
    assert maps_page.map_data(spec, comments=False)["answerUrl"] is None


def test_the_details_sit_in_the_sidebar_and_the_other_maps_beside_it(app, conn) -> None:
    maps.add(conn, _spec())
    body = _get(app, "/maps/launch").body
    side = body[body.index('data-side="right"') :]
    assert 'id="mp-panel"' in side and "Pick a piece on the map" in side
    assert body.count('id="mp-panel"') == 1
    assert 'data-side="left"' not in body, "one map needs no list of maps"
    other = {**_spec(), "key": "second", "title": "Another map"}
    maps.add(conn, other)
    body = _get(app, "/maps/launch").body
    left = body[body.index('data-side="left"') : body.index("<main")]
    assert "Another map" in left and left.count("aria-current=page") == 1


def test_the_map_page_has_every_part_in_order(app, conn) -> None:
    spec = _spec()
    spec["nodes"].append(_decision_node())
    maps.add(conn, spec)
    body = _get(app, "/maps/launch").body
    order = [
        "The launch waits on one check",
        "The check blocks it.",
        'id="mp-map"',
        "Show everything as a table",
        "Not verified",
        "Sources:",
    ]
    at = [body.index(s) for s in order]
    assert at == sorted(at)
    assert 'data-walk="w"' in body and 'data-status="done"' in body and 'id="mp-owner"' in body
    assert "/#card=map%3Alaunch%3Arollout" in body
    assert "prefers-reduced-motion" in body and "node=" in body
    listing = _get(app, "/maps").body
    assert "The check blocks it." in listing and "Everything else" not in listing
    assert "1 decision for you" in listing
    assert _get(app, "/maps/nothing-here").status == 404


def test_the_nav_badge_counts_maps_with_news_or_decisions(app, conn) -> None:
    def badge() -> str | None:
        m = re.search(
            r'href="/maps"[^>]*>.*?Maps</span>(?: <span class="cc-badge"[^>]*>(\d+)</span>)?',
            _get(app, "/history").body,
        )
        return m.group(1) if m else "missing"

    assert badge() is None
    maps.add(conn, _spec())
    assert badge() == "1"  # new and unopened
    _get(app, "/maps/launch")
    assert badge() is None
    spec = _spec()
    spec["nodes"].append(_decision_node())
    maps.add(conn, spec)
    _get(app, "/maps/launch")
    assert badge() == "1"  # opened, but a decision waits
    deck.answer(conn, "map:launch:rollout", action="answer", value="ramp")
    assert badge() is None
    nav = _get(app, "/").body
    assert nav.index(">Your desk") < nav.index(">Maps") < nav.index(">Replies")


@pytest.mark.integration
def test_the_demo_has_a_map_with_a_decision_and_two_walks(tmp_path, monkeypatch) -> None:
    spec = maps.validate(demo.launch_map())
    assert len(spec["walks"]) == 2 and len({n["lane"] for n in spec["nodes"]}) == 5
    assert sum(1 for n in spec["nodes"] if n.get("decision")) == 1
    assert len({n["status"] for n in spec["nodes"]}) >= 4
    home = tmp_path / "demo" / ".mm"
    assert cli.main(["app", "demo", "--home", str(home)]) == 0
    monkeypatch.setenv("MM_HOME", str(home))
    conn = init_db()
    row = maps.get(conn, "sharing-launch")
    assert row["revision"] == 2 and maps.changed_since_viewed(row) == {"access"}
    assert deck.find(conn, "map:sharing-launch:rollout") is not None
