"""Maps: many connected pieces shown at once, the way a whiteboard sketch would.

A map answers a question about how things connect: a proposal with
dependencies, a launch and what blocks it, an architecture, why something broke.
The pieces can be anything (services, repositories, pull requests, tickets,
people, decisions, risks, steps), and each map defines its own statuses and lanes.

``mm map add --file map.json`` validates a spec and stores it; the same key again
is a revision. The old spec is kept in ``map_revisions``, and every node whose
content changed is stamped with the new revision, so the app marks the nodes
that changed since the user last opened the map.

The spec
--------
``key``, ``title`` (the takeaway, as a sentence), ``summary`` (1-4 short
paragraphs, answer first: a list of strings, or one string with blank lines),
``statuses``, ``lanes``, ``nodes``, ``edges``, and optionally ``walks``,
``not_verified`` and ``sources``:

- a status: ``id``, ``label``, ``icon`` (one or two characters) and ``tone``, one
  of :data:`TONES`; the tone picks the house color, so a spec never carries one.
- a lane: ``id``, ``title``, ``sub``.
- a node: ``id``, ``lane``, ``title``, ``status``, and optionally ``row`` (0 at
  the top; laid out automatically when absent), ``sub``, ``owners``, ``desc``,
  ``links`` ([{label, url}]), ``evidence`` and ``decision`` ({question,
  options: [{value, label, description}], recommend}).
- an edge: ``from``, ``to``, ``reason`` (a few words) and ``kind``, one of
  :data:`EDGE_KINDS`.
- a walk: ``id``, ``label``, ``path`` (node ids) and ``mode``: ``path`` pulses
  along the edges from one node to the next (each step must be joined by an
  edge), ``spotlight`` lights the set at once.
- ``not_verified``: strings; ``sources``: [{label, url}] (``url`` optional).

A link is ``https://`` or a path in the app (``/maps/other#node=x``); anything
else is refused. Titles have length limits so they fit their box.

Decisions
---------
A node with a ``decision`` becomes a card on the deck, key
``map:<map key>:<node id>``, through the deck's own card store, so the user
answers it the same way as every other card. The card links back to the map with
the node selected (``/maps/<key>#node=<id>``). A revision updates an open card,
withdraws one whose decision went away, and never re-asks one already answered.

Comments
--------
Every node takes comments in the app. A comment raises ``app_map_comment``; the
manager reads new ones with ``mm map comments K --unread`` and answers with
``mm map resolve K ID --note``, which shows the reply under the comment.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
from typing import Any
from urllib.parse import quote, urlsplit

from middle_manager import deck
from middle_manager.command_center import wake

TONES = ("good", "active", "todo", "warn", "risk", "neutral")
EDGE_KINDS = ("flow", "feeds", "blocks", "decides")
WALK_MODES = ("path", "spotlight")

_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: Length limits, in characters. A node's title and sub must fit its box on one
#: line each; the rest keep the panel and the table readable.
LIMITS = {
    "map_title": 140,
    "paragraph": 700,
    "status_label": 18,
    "status_icon": 2,
    "lane_title": 28,
    "lane_sub": 36,
    "node_title": 26,
    "node_sub": 34,
    "owner": 40,
    "desc": 1200,
    "evidence": 600,
    "link_label": 80,
    "url": 2000,
    "reason": 30,
    "walk_label": 36,
    "question": 160,
    "option_label": 60,
    "option_description": 200,
    "not_verified": 400,
    "source_label": 120,
}
MAX_NODES = 60
MAX_LANES = 8
MAX_ROWS = 30
MAX_PARAGRAPHS = 4
MAX_OWNERS = 6
MAX_LINKS = 12
MAX_COMMENT = 4000

_TOP = {
    "key",
    "title",
    "summary",
    "statuses",
    "lanes",
    "nodes",
    "edges",
    "walks",
    "not_verified",
    "sources",
}
_FIELDS = {
    "status": {"id", "label", "icon", "tone"},
    "lane": {"id", "title", "sub"},
    "node": {
        "id",
        "lane",
        "row",
        "title",
        "sub",
        "status",
        "owners",
        "desc",
        "links",
        "evidence",
        "decision",
    },
    "edge": {"from", "to", "reason", "kind"},
    "walk": {"id", "label", "path", "mode"},
    "link": {"label", "url"},
    "decision": {"question", "options", "recommend"},
    "option": {"value", "label", "description"},
}
#: The node fields whose change marks the node as changed in a revision.
_NODE_CONTENT = (
    "lane",
    "title",
    "sub",
    "status",
    "owners",
    "desc",
    "links",
    "evidence",
    "decision",
)


class MapError(Exception):
    """A spec that cannot be stored, with every problem found in it."""

    def __init__(self, problems: list[str] | str) -> None:
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))

    def __str__(self) -> str:
        if len(self.problems) == 1:
            return self.problems[0]
        return "the map has problems:\n" + "\n".join(f"- {p}" for p in self.problems)


# --------------------------------------------------------------------------- validation


def safe_url(url: Any) -> bool:
    """An ``https://`` address, or a path inside the app (``/...`` but never ``//...``)."""
    if not isinstance(url, str) or not url or len(url) > LIMITS["url"]:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    if url.startswith("/"):
        return not url.startswith("//") and "\\" not in url
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.netloc) and "\\" not in url


class _Checker:
    def __init__(self) -> None:
        self.problems: list[str] = []

    def fail(self, text: str) -> None:
        self.problems.append(text)

    def obj(self, value: Any, kind: str, where: str) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            self.fail(f"{where} must be an object")
            return None
        extra = sorted(set(value) - _FIELDS[kind])
        if extra:
            allowed = ", ".join(sorted(_FIELDS[kind]))
            self.fail(f"{where} has unknown field(s) {', '.join(extra)} (allowed: {allowed})")
        return value

    def text(
        self, value: Any, where: str, limit: str, *, required: bool = True, default: str = ""
    ) -> str:
        if value is None or (isinstance(value, str) and not value.strip()):
            if required:
                self.fail(f"{where} is required")
            return default
        if not isinstance(value, str):
            self.fail(f"{where} must be a string")
            return default
        value = " ".join(value.split()) if limit not in ("desc", "paragraph") else value.strip()
        if len(value) > LIMITS[limit]:
            self.fail(
                f"{where} is {len(value)} characters; the limit is {LIMITS[limit]}"
                + (" so it fits its box" if limit in ("node_title", "node_sub") else "")
                + f": {value[:40]!r}…"
            )
        return value

    def ident(self, value: Any, where: str, pattern: re.Pattern[str] = _ID) -> str:
        if not isinstance(value, str) or not pattern.match(value):
            self.fail(
                f"{where} {value!r} must be a short id: letters, digits, _ and - "
                "(starting with a letter or digit)"
            )
            return ""
        return value

    def items(self, value: Any, where: str, *, required: bool = False) -> list[Any]:
        if value is None:
            if required:
                self.fail(f"{where} is required")
            return []
        if not isinstance(value, list):
            self.fail(f"{where} must be a list")
            return []
        if required and not value:
            self.fail(f"{where} needs at least one entry")
        return value

    def link(self, value: Any, where: str, *, url_required: bool = True) -> dict[str, str] | None:
        link = self.obj(value, "link", where)
        if link is None:
            return None
        label = self.text(link.get("label"), f"{where}.label", "link_label")
        url = link.get("url")
        if url is None and not url_required:
            return {"label": label}
        if not safe_url(url):
            self.fail(
                f"{where}.url {url!r} must start with https:// or be a path in the app "
                "(starting with a single /)"
            )
            return None
        return {"label": label, "url": url}


def _summary(c: _Checker, value: Any) -> list[str]:
    if isinstance(value, str):
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", value) if p.strip()]
    elif isinstance(value, list) and all(isinstance(p, str) for p in value):
        paragraphs = [p.strip() for p in value if p.strip()]
    else:
        c.fail("summary must be a string or a list of paragraphs")
        return []
    if not paragraphs:
        c.fail("summary is required: answer the question first")
    if len(paragraphs) > MAX_PARAGRAPHS:
        c.fail(f"summary has {len(paragraphs)} paragraphs; keep it to {MAX_PARAGRAPHS} or fewer")
    return [c.text(p, f"summary paragraph {n}", "paragraph") for n, p in enumerate(paragraphs, 1)]


def _decision(c: _Checker, value: Any, where: str) -> dict[str, Any] | None:
    d = c.obj(value, "decision", where)
    if d is None:
        return None
    question = c.text(d.get("question"), f"{where}.question", "question")
    options = []
    raw = c.items(d.get("options"), f"{where}.options", required=True)
    if raw and not deck.MIN_OPTIONS <= len(raw) <= deck.MAX_OPTIONS:
        c.fail(f"{where} needs {deck.MIN_OPTIONS}-{deck.MAX_OPTIONS} options, has {len(raw)}")
    for n, item in enumerate(raw):
        o = c.obj(item, "option", f"{where}.options[{n}]")
        if o is None:
            continue
        options.append(
            {
                "value": c.ident(o.get("value"), f"{where}.options[{n}].value", _VALUE),
                "label": c.text(o.get("label"), f"{where}.options[{n}].label", "option_label"),
                "description": c.text(
                    o.get("description"),
                    f"{where}.options[{n}].description",
                    "option_description",
                    required=False,
                ),
            }
        )
    values = [o["value"] for o in options]
    if len(set(values)) != len(values):
        c.fail(f"{where} option values must be distinct")
    recommend = d.get("recommend")
    if recommend not in values:
        c.fail(
            f"{where}.recommend {recommend!r} must be one of its option values "
            f"({', '.join(v for v in values if v) or 'none'})"
        )
    return {"question": question, "options": options, "recommend": recommend}


def validate(spec: Any) -> dict[str, Any]:
    """Check a map spec and return it normalized; raise :class:`MapError` with every problem."""
    c = _Checker()
    if not isinstance(spec, dict):
        raise MapError("a map spec is a JSON object")
    extra = sorted(set(spec) - _TOP)
    if extra:
        c.fail(
            f"unknown top-level field(s) {', '.join(extra)} (allowed: {', '.join(sorted(_TOP))})"
        )
    key = spec.get("key")
    if not isinstance(key, str) or not _KEY.match(key):
        c.fail(f"key {key!r} must be letters, digits and . _ - (at most 64)")
    out: dict[str, Any] = {
        "key": key,
        "title": c.text(spec.get("title"), "title", "map_title"),
        "summary": _summary(c, spec.get("summary")),
    }

    statuses = []
    for n, item in enumerate(c.items(spec.get("statuses"), "statuses", required=True)):
        s = c.obj(item, "status", f"statuses[{n}]")
        if s is None:
            continue
        tone = s.get("tone")
        if tone not in TONES:
            c.fail(f"statuses[{n}].tone {tone!r} must be one of {', '.join(TONES)}")
        icon = s.get("icon")
        if not isinstance(icon, str) or not icon.strip() or len(icon.strip()) > 2:
            c.fail(f"statuses[{n}].icon must be one or two characters, like ✓ or !")
            icon = "·"
        statuses.append(
            {
                "id": c.ident(s.get("id"), f"statuses[{n}].id"),
                "label": c.text(s.get("label"), f"statuses[{n}].label", "status_label"),
                "icon": icon.strip(),
                "tone": tone,
            }
        )

    lanes = []
    for n, item in enumerate(c.items(spec.get("lanes"), "lanes", required=True)):
        lane = c.obj(item, "lane", f"lanes[{n}]")
        if lane is None:
            continue
        lanes.append(
            {
                "id": c.ident(lane.get("id"), f"lanes[{n}].id"),
                "title": c.text(lane.get("title"), f"lanes[{n}].title", "lane_title"),
                "sub": c.text(lane.get("sub"), f"lanes[{n}].sub", "lane_sub", required=False),
            }
        )
    if len(lanes) > MAX_LANES:
        c.fail(f"the map has {len(lanes)} lanes; at most {MAX_LANES} fit, so split it")

    for name, group in (("statuses", statuses), ("lanes", lanes)):
        _duplicates(c, name, [x["id"] for x in group])
    status_ids = {s["id"] for s in statuses}
    lane_ids = {lane["id"] for lane in lanes}

    nodes = []
    for n, item in enumerate(c.items(spec.get("nodes"), "nodes", required=True)):
        node = c.obj(item, "node", f"nodes[{n}]")
        if node is None:
            continue
        nid = c.ident(node.get("id"), f"nodes[{n}].id")
        where = f"node {nid or n!r}"
        lane = node.get("lane")
        if lane not in lane_ids:
            c.fail(f"{where} is in lane {lane!r}, which is not one of the lanes")
        status = node.get("status")
        if status not in status_ids:
            c.fail(f"{where} has status {status!r}, which is not one of the statuses")
        row = node.get("row")
        if row is not None and (
            isinstance(row, bool) or not isinstance(row, int) or not 0 <= row < MAX_ROWS
        ):
            c.fail(f"{where}.row must be a whole number from 0 to {MAX_ROWS - 1}")
            row = None
        owners = []
        for m, owner in enumerate(c.items(node.get("owners"), f"{where}.owners")):
            owners.append(c.text(owner, f"{where}.owners[{m}]", "owner"))
        if len(owners) > MAX_OWNERS:
            c.fail(f"{where} has {len(owners)} owners; at most {MAX_OWNERS}")
        links = []
        for m, link in enumerate(c.items(node.get("links"), f"{where}.links")):
            checked = c.link(link, f"{where}.links[{m}]")
            if checked:
                links.append(checked)
        if len(links) > MAX_LINKS:
            c.fail(f"{where} has {len(links)} links; at most {MAX_LINKS}")
        entry: dict[str, Any] = {
            "id": nid,
            "lane": lane,
            "row": row,
            "title": c.text(node.get("title"), f"{where}.title", "node_title"),
            "sub": c.text(node.get("sub"), f"{where}.sub", "node_sub", required=False),
            "status": status,
            "owners": owners,
            "desc": c.text(node.get("desc"), f"{where}.desc", "desc", required=False),
            "links": links,
            "evidence": c.text(
                node.get("evidence"), f"{where}.evidence", "evidence", required=False
            ),
            "decision": None,
        }
        if node.get("decision") is not None:
            entry["decision"] = _decision(c, node["decision"], f"{where}.decision")
        nodes.append(entry)
    if len(nodes) > MAX_NODES:
        c.fail(f"the map has {len(nodes)} nodes; at most {MAX_NODES}, so split it")
    _duplicates(c, "nodes", [x["id"] for x in nodes])
    node_ids = {x["id"] for x in nodes}
    taken: dict[tuple[str, int], str] = {}
    for x in nodes:
        if x["row"] is None:
            continue
        spot = (x["lane"], x["row"])
        if spot in taken:
            c.fail(
                f"nodes {taken[spot]!r} and {x['id']!r} are both at row {x['row']} of lane "
                f"{x['lane']!r}; boxes cannot overlap"
            )
        taken[spot] = x["id"]

    edges = []
    seen_edges: set[tuple[str, str]] = set()
    for n, item in enumerate(c.items(spec.get("edges"), "edges")):
        e = c.obj(item, "edge", f"edges[{n}]")
        if e is None:
            continue
        a, b = e.get("from"), e.get("to")
        where = f"edge {a!r} -> {b!r}"
        for end in (a, b):
            if end not in node_ids:
                c.fail(f"{where} points at {end!r}, which is not a node")
        if a == b:
            c.fail(f"{where} goes from a node to itself")
        if (a, b) in seen_edges:
            c.fail(f"{where} is listed twice")
        seen_edges.add((a, b))
        kind = e.get("kind")
        if kind not in EDGE_KINDS:
            c.fail(f"{where}.kind {kind!r} must be one of {', '.join(EDGE_KINDS)}")
        edges.append(
            {
                "from": a,
                "to": b,
                "reason": c.text(e.get("reason"), f"{where}.reason", "reason"),
                "kind": kind,
            }
        )

    joined = {frozenset((e["from"], e["to"])) for e in edges}
    walks = []
    for n, item in enumerate(c.items(spec.get("walks"), "walks")):
        w = c.obj(item, "walk", f"walks[{n}]")
        if w is None:
            continue
        wid = c.ident(w.get("id"), f"walks[{n}].id")
        where = f"walk {wid or n!r}"
        mode = w.get("mode", "path")
        if mode not in WALK_MODES:
            c.fail(f"{where}.mode {mode!r} must be one of {', '.join(WALK_MODES)}")
        path = c.items(w.get("path"), f"{where}.path", required=True)
        for step in path:
            if step not in node_ids:
                c.fail(f"{where} goes through {step!r}, which is not a node")
        if mode == "path":
            for a, b in zip(path, path[1:], strict=False):
                if a in node_ids and b in node_ids and frozenset((a, b)) not in joined:
                    c.fail(
                        f"{where} steps from {a!r} to {b!r}, but no edge joins them "
                        "(add the edge, or make it a spotlight walk)"
                    )
        walks.append(
            {
                "id": wid,
                "label": c.text(w.get("label"), f"{where}.label", "walk_label"),
                "path": [p for p in path if isinstance(p, str)],
                "mode": mode,
            }
        )
    _duplicates(c, "walks", [w["id"] for w in walks])

    not_verified = [
        c.text(t, f"not_verified[{n}]", "not_verified")
        for n, t in enumerate(c.items(spec.get("not_verified"), "not_verified"))
    ]
    sources = []
    for n, item in enumerate(c.items(spec.get("sources"), "sources")):
        checked = c.link(item, f"sources[{n}]", url_required=False)
        if checked:
            sources.append(checked)

    if c.problems:
        raise MapError(c.problems)
    out.update(
        statuses=statuses,
        lanes=lanes,
        nodes=nodes,
        edges=edges,
        walks=walks,
        not_verified=not_verified,
        sources=sources,
    )
    return out


def _duplicates(c: _Checker, name: str, ids: list[str]) -> None:
    seen: set[str] = set()
    for i in ids:
        if i and i in seen:
            c.fail(f"{name} has the id {i!r} more than once")
        seen.add(i)


# --------------------------------------------------------------------------- layout


def layout(spec: dict[str, Any]) -> dict[str, int]:
    """The row of every node: the author's where given, otherwise worked out.

    A node's depth is the length of the longest chain of edges leading into it
    (cycles are cut). Lanes are filled left to right; within a lane, nodes without
    a row are placed in depth order, so the pieces others depend on come first.
    Each one goes to the free row nearest the average row of its neighbors already
    placed (so arrows between lanes run mostly level, left to right), or the first
    free row when it has none. A row holds one box per lane, so boxes never overlap.
    """
    ids = [n["id"] for n in spec["nodes"]]
    order = {nid: i for i, nid in enumerate(ids)}
    incoming: dict[str, list[str]] = {nid: [] for nid in ids}
    adjacent: dict[str, set[str]] = {nid: set() for nid in ids}
    for e in spec["edges"]:
        if e["from"] in incoming and e["to"] in incoming:
            incoming[e["to"]].append(e["from"])
            adjacent[e["to"]].add(e["from"])
            adjacent[e["from"]].add(e["to"])
    depth: dict[str, int] = {}

    def visit(nid: str, stack: set[str]) -> int:
        if nid in depth:
            return depth[nid]
        stack.add(nid)
        best = 0
        for up in incoming[nid]:
            if up not in stack:
                best = max(best, visit(up, stack) + 1)
        stack.discard(nid)
        depth[nid] = best
        return best

    for nid in ids:
        visit(nid, set())
    rows: dict[str, int] = {n["id"]: n["row"] for n in spec["nodes"] if n.get("row") is not None}
    by_lane: dict[str, list[dict[str, Any]]] = {}
    for n in spec["nodes"]:
        by_lane.setdefault(n["lane"], []).append(n)
    tallest = max((len(m) for m in by_lane.values()), default=1)
    for lane in spec["lanes"]:
        members = by_lane.get(lane["id"], [])
        used = {n["row"] for n in members if n.get("row") is not None}
        auto = sorted(
            (n for n in members if n.get("row") is None),
            key=lambda n: (depth[n["id"]], order[n["id"]]),
        )
        for n in auto:
            placed = [rows[a] for a in adjacent[n["id"]] if a in rows]
            want = min(int(sum(placed) / len(placed) + 0.5), tallest - 1) if placed else 0
            free = [r for r in range(MAX_ROWS * 2) if r not in used]
            row = min(free, key=lambda r: (abs(r - want), r)) if placed else free[0]
            rows[n["id"]] = row
            used.add(row)
    return rows


# --------------------------------------------------------------------------- storage


def _node_hash(spec: dict[str, Any], node: dict[str, Any]) -> str:
    """What the user would notice changed about a node: its content and its arrows."""
    content = {k: node.get(k) for k in _NODE_CONTENT}
    content["edges"] = sorted(
        [e["from"], e["to"], e["reason"], e["kind"]]
        for e in spec["edges"]
        if node["id"] in (e["from"], e["to"])
    )
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:16]


def card_key(map_key: str, node_id: str) -> str:
    return f"map:{map_key}:{node_id}"


def node_url(map_key: str, node_id: str) -> str:
    return f"/maps/{quote(map_key)}#node={quote(node_id)}"


def _card_body(spec: dict[str, Any], node: dict[str, Any]) -> str:
    e = html.escape
    parts = [
        f"<p>From the map <strong>{e(spec['title'])}</strong>, on "
        f"<strong>{e(node['title'])}</strong>.</p>"
    ]
    if node.get("desc"):
        parts.append(f"<p>{e(node['desc'])}</p>")
    if node.get("evidence"):
        parts.append(f'<p class="ads-muted">Evidence: {e(node["evidence"])}</p>')
    parts.append(
        f'<p><a href="{e(node_url(spec["key"], node["id"]))}">See it on the map</a>, with '
        "what it depends on and what it unblocks.</p>"
    )
    return "\n".join(parts)


def _card_row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM cards WHERE key = ?", (key,)).fetchone()


def _sync_cards(
    conn: sqlite3.Connection, spec: dict[str, Any], before: dict[str, Any] | None
) -> list[str]:
    """Put each decision node on the deck; withdraw the ones that went away. Returns notes."""
    notes: list[str] = []
    wanted = {n["id"]: n for n in spec["nodes"] if n.get("decision")}
    for nid, node in wanted.items():
        key = card_key(spec["key"], nid)
        d = node["decision"]
        body = _card_body(spec, node)
        options = [deck.Option(o["value"], o["label"], o["description"]) for o in d["options"]]
        row = _card_row(conn, key)
        if row is not None and row["status"] in deck.SETTLED:
            said = row["answer"] or row["written"] or row["status"]
            notes.append(
                f"the decision on {nid} was already {row['status']} ({said}); it is not asked "
                "again (a new question needs a new node id)"
            )
            continue
        if row is not None and row["status"] in deck.SHOWN:
            same = (
                row["title"] == d["question"]
                and (row["body"] or "") == body
                and json.loads(row["options"] or "[]")
                == [
                    {**o.to_dict(), "recommended": o.value == d["recommend"], "as_built": False}
                    for o in options
                ]
            )
            if same:
                continue
        try:
            deck.add_card(
                conn,
                key=key,
                title=d["question"],
                body=body,
                options=options,
                recommend=d["recommend"],
            )
        except deck.CardError as exc:
            notes.append(f"the decision on {nid} could not go on the deck: {exc}")
    for node in (before or {}).get("nodes", []):
        if node.get("decision") and node["id"] not in wanted:
            row = _card_row(conn, card_key(spec["key"], node["id"]))
            if row is not None and row["status"] in deck.SHOWN:
                deck.withdraw(conn, row["key"])
                notes.append(f"the decision on {node['id']} left the map; its card was withdrawn")
    return notes


def add(conn: sqlite3.Connection, spec: Any) -> tuple[sqlite3.Row, list[str], list[str]]:
    """Store or revise a map. Returns the row, the ids of nodes changed, and notes."""
    spec = validate(spec)
    key = spec["key"]
    now = wake.now_iso()
    hashes = {n["id"]: _node_hash(spec, n) for n in spec["nodes"]}
    existing = conn.execute("SELECT * FROM maps WHERE key = ?", (key,)).fetchone()
    before = None
    if existing is None:
        revision = 1
        changes = {nid: {"revision": 1, "hash": h} for nid, h in hashes.items()}
        changed = list(hashes)
        cur = conn.execute(
            "INSERT INTO maps (key, title, spec, node_changes, revision, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 1, ?, ?)",
            (key, spec["title"], json.dumps(spec), json.dumps(changes), now, now),
        )
        map_id = int(cur.lastrowid)
    else:
        map_id = int(existing["id"])
        revision = int(existing["revision"]) + 1
        before = json.loads(existing["spec"])
        old = json.loads(existing["node_changes"] or "{}")
        changes, changed = {}, []
        for nid, h in hashes.items():
            prior = old.get(nid)
            if prior is not None and prior.get("hash") == h:
                changes[nid] = prior
            else:
                changes[nid] = {"revision": revision, "hash": h}
                changed.append(nid)
        conn.execute(
            "UPDATE maps SET title = ?, spec = ?, node_changes = ?, revision = ?, updated_at = ? "
            "WHERE id = ?",
            (spec["title"], json.dumps(spec), json.dumps(changes), revision, now, map_id),
        )
    conn.execute(
        "INSERT INTO map_revisions (map_id, revision, spec, created_at) VALUES (?, ?, ?, ?)",
        (map_id, revision, json.dumps(spec), now),
    )
    conn.commit()
    notes = _sync_cards(conn, spec, before)
    return get(conn, key), changed, notes


def get(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM maps WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise MapError(f"no map {key!r} (see `mm map list`)")
    return row


def spec_of(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["spec"])


def revision_spec(conn: sqlite3.Connection, row: sqlite3.Row, revision: int) -> dict | None:
    found = conn.execute(
        "SELECT spec FROM map_revisions WHERE map_id = ? AND revision = ?", (row["id"], revision)
    ).fetchone()
    return json.loads(found["spec"]) if found else None


def list_maps(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM maps ORDER BY updated_at DESC, id DESC").fetchall())


def changed_since_viewed(row: sqlite3.Row) -> set[str]:
    """Ids of the nodes that changed since the user last opened the map."""
    viewed = int(row["viewed_revision"] or 0)
    if viewed == 0:
        return set()
    changes = json.loads(row["node_changes"] or "{}")
    return {nid for nid, c in changes.items() if int(c.get("revision", 1)) > viewed}


def removed_since_viewed(conn: sqlite3.Connection, row: sqlite3.Row) -> list[str]:
    """Titles of the nodes on the map the user last saw that are gone now."""
    viewed = int(row["viewed_revision"] or 0)
    if viewed == 0 or viewed >= int(row["revision"]):
        return []
    old = revision_spec(conn, row, viewed)
    if old is None:
        return []
    now = {n["id"] for n in spec_of(row)["nodes"]}
    return [n["title"] for n in old["nodes"] if n["id"] not in now]


def mark_viewed(conn: sqlite3.Connection, key: str) -> None:
    conn.execute(
        "UPDATE maps SET viewed_revision = revision, viewed_at = ? WHERE key = ?",
        (wake.now_iso(), key),
    )
    conn.commit()


def decision_cards(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, sqlite3.Row]:
    """The deck card of each decision node on the map, by node id."""
    out = {}
    for node in spec_of(row)["nodes"]:
        if node.get("decision"):
            card = _card_row(conn, card_key(row["key"], node["id"]))
            if card is not None:
                out[node["id"]] = card
    return out


def open_decisions(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    return sum(1 for c in decision_cards(conn, row).values() if c["status"] == "open")


def needs_attention(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Unread changes (or never opened) or a decision still waiting on the user."""
    unread = int(row["viewed_revision"] or 0) < int(row["revision"])
    return unread or open_decisions(conn, row) > 0


def attention_count(conn: sqlite3.Connection) -> int:
    return sum(1 for row in list_maps(conn) if needs_attention(conn, row))


# --------------------------------------------------------------------------- comments


def comments(
    conn: sqlite3.Connection, key: str, *, unread: bool = False, mark_read: bool = False
) -> list[sqlite3.Row]:
    row = get(conn, key)
    sql = "SELECT * FROM map_comments WHERE map_id = ?"
    if unread:
        sql += " AND read_at IS NULL"
    rows = list(conn.execute(sql + " ORDER BY id", (row["id"],)).fetchall())
    if mark_read and rows:
        marks = ",".join("?" for _ in rows)
        conn.execute(
            f"UPDATE map_comments SET read_at = ? WHERE read_at IS NULL AND id IN ({marks})",
            (wake.now_iso(), *[r["id"] for r in rows]),
        )
        conn.commit()
    return rows


def unresolved_count(conn: sqlite3.Connection, map_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM map_comments WHERE map_id = ? AND resolved_at IS NULL", (map_id,)
        ).fetchone()[0]
    )


def add_comment(conn: sqlite3.Connection, key: str, node_id: str, body: str) -> int:
    row = get(conn, key)
    body = (body or "").strip()
    if not body:
        raise MapError("the comment is empty")
    if len(body) > MAX_COMMENT:
        raise MapError(f"a comment is at most {MAX_COMMENT} characters")
    node = next((n for n in spec_of(row)["nodes"] if n["id"] == node_id), None)
    if node is None:
        raise MapError(f"map {key} has no node {node_id!r}")
    cur = conn.execute(
        "INSERT INTO map_comments (map_id, node, body, revision, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (row["id"], node_id, body, row["revision"], wake.now_iso()),
    )
    comment_id = int(cur.lastrowid)
    conn.commit()
    wake.raise_request(
        conn,
        kind=wake.MAP_COMMENT,
        subject=f"Comment on “{node['title']}” in the map “{row['title']}”",
        summary=f"The user wrote: {json.dumps(body)} (at {node_url(key, node_id)})",
        ack=f'mm map resolve {key} {comment_id} --note "<your reply>"',
        payload={"map": key, "comment_id": comment_id, "node": node_id},
    )
    return comment_id


def resolve(conn: sqlite3.Connection, key: str, comment_id: int, note: str) -> None:
    row = get(conn, key)
    note = (note or "").strip()
    if not note:
        raise MapError("--note is the reply the user sees under their comment")
    found = conn.execute(
        "SELECT * FROM map_comments WHERE id = ? AND map_id = ?", (comment_id, row["id"])
    ).fetchone()
    if found is None:
        raise MapError(f"map {key} has no comment {comment_id}")
    now = wake.now_iso()
    conn.execute(
        "UPDATE map_comments SET resolved_at = ?, resolution = ?, read_at = COALESCE(read_at, ?) "
        "WHERE id = ?",
        (now, note, now, comment_id),
    )
    conn.commit()
    wake.handle_matching(conn, wake.MAP_COMMENT, map=key, comment_id=comment_id)


# --------------------------------------------------------------------------- the deck


def _answer_hook(conn: sqlite3.Connection, card: deck.Card, outcome: deck.Outcome) -> list[str]:
    if not card.key.startswith("map:") or outcome.action == "put_aside":
        return []
    _, map_key, node_id = card.key.split(":", 2)
    return [
        f"It came from the map {map_key} (node {node_id}): revise the map with `mm map add` "
        "so it shows the call."
    ]


deck.register_answer_hook(_answer_hook)
