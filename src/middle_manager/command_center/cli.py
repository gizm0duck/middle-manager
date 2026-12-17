"""The Command Center's commands: ``mm app``, ``doc``, ``map``, ``routine``, ``workstream``
and ``inbox``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def add_parsers(sub) -> None:
    app = sub.add_parser(
        "app",
        help="the Command Center: print its URL, or serve, list browser requests, seed a demo",
        description="With no subcommand: print the Command Center's URL and open it if possible.",
    )
    app.add_argument(
        "--no-open", action="store_true", help="print the URL and whether it is up; open nothing"
    )
    asub = app.add_subparsers(dest="app_cmd")
    serve = asub.add_parser("serve", help="run the Command Center in the foreground")
    serve.add_argument("--port", type=int, default=None, help="default: [app] port in config")
    pend = asub.add_parser(
        "pending", help="what the user asked for in the browser that the manager has not handled"
    )
    pend.add_argument("--json", action="store_true")
    ack = asub.add_parser("ack", help="mark a browser request handled")
    ack.add_argument("id", type=int)
    ack.add_argument(
        "--note",
        default=None,
        help="what you did, in plain words; the user reads it beside their answer",
    )
    reply = asub.add_parser("reply", help="answer a message the user sent from the Command Center")
    reply.add_argument("id", type=int)
    reply.add_argument(
        "--text", required=True, help="your reply; the user reads it under their message"
    )
    demo = asub.add_parser("demo", help="seed a throwaway home with sample state to look at")
    demo.add_argument("--home", type=Path, default=None, help="default: a new temp directory")
    demo.add_argument("--serve", action="store_true", help="then serve it in the foreground")
    demo.add_argument("--port", type=int, default=None)
    app.set_defaults(func=_cmd_app)

    doc = sub.add_parser(
        "doc", help="proposals (for review) and documents (briefs to read) the user comments on"
    )
    dsub = doc.add_subparsers(dest="doc_cmd", required=True)
    dadd = dsub.add_parser("add", help="add a proposal or a document, or revise it (same key)")
    dadd.add_argument("--key", required=True)
    dadd.add_argument("--title", required=True)
    dadd.add_argument("--file", type=Path, required=True, help="Markdown or HTML")
    dadd.add_argument("--format", choices=["markdown", "html"], default=None)
    dadd.add_argument(
        "--kind",
        choices=["proposal", "document"],
        default=None,
        help="proposal: asks for the user's review; document: a brief or overview to read, "
        "no review asked (default: proposal; a revision keeps the kind it has)",
    )
    dlist = dsub.add_parser("list", help="every proposal and document, newest first")
    dlist.add_argument("--json", action="store_true")
    dcom = dsub.add_parser("comments", help="the user's comments on a proposal or document")
    dcom.add_argument("key")
    dcom.add_argument("--unread", action="store_true", help="only new ones (marks them read)")
    dcom.add_argument("--json", action="store_true")
    dres = dsub.add_parser("resolve", help="reply to a comment; the reply shows under it")
    dres.add_argument("key")
    dres.add_argument("comment_id", type=int)
    dres.add_argument("--note", required=True)
    dexp = dsub.add_parser(
        "export",
        help="write a proposal or document as one standalone HTML file to share outside the app",
    )
    dexp.add_argument("key")
    dexp.add_argument(
        "--out", type=Path, default=None, help="default: <MM_HOME>/exports/<key>.html"
    )
    dexp.add_argument(
        "--with-comments",
        action="store_true",
        help="include each section's comments and replies (off by default: often internal)",
    )
    dexp.add_argument(
        "--no-maps",
        action="store_true",
        help="show linked maps as a table of their pieces instead of the interactive map",
    )
    doc.set_defaults(func=_cmd_doc)

    mp = sub.add_parser("map", help="maps of many connected pieces for the user to explore")
    msub = mp.add_subparsers(dest="map_cmd", required=True)
    madd = msub.add_parser("add", help="add a map from a JSON spec, or revise it (same key)")
    madd.add_argument("--file", type=Path, required=True, help="the map spec (JSON)")
    mlist = msub.add_parser("list", help="every map, newest first")
    mlist.add_argument("--json", action="store_true")
    mshow = msub.add_parser("show", help="one map: its pieces, arrows, changes and decisions")
    mshow.add_argument("key")
    mshow.add_argument("--json", action="store_true")
    mcom = msub.add_parser("comments", help="the user's comments on a map")
    mcom.add_argument("key")
    mcom.add_argument("--unread", action="store_true", help="only new ones (marks them read)")
    mcom.add_argument("--json", action="store_true")
    mres = msub.add_parser("resolve", help="reply to a comment; the reply shows under it")
    mres.add_argument("key")
    mres.add_argument("comment_id", type=int)
    mres.add_argument("--note", required=True)
    mexp = msub.add_parser(
        "export", help="write the map as one standalone, read-only HTML file to share"
    )
    mexp.add_argument("key")
    mexp.add_argument(
        "--out", type=Path, default=None, help="default: <MM_HOME>/exports/maps/<key>.html"
    )
    mp.set_defaults(func=_cmd_map)

    rt = sub.add_parser(
        "routine", help="recurring work made repeatable: run, inspect and offer routines"
    )
    rsub = rt.add_subparsers(dest="routine_cmd", required=True)
    rlist = rsub.add_parser("list", help="every routine on this machine")
    rlist.add_argument("--json", action="store_true")
    rinst = rsub.add_parser(
        "install",
        help="install the routines Middle Manager ships that this home lacks and never had "
        "(never overwrites; a scheduled one is installed paused)",
    )
    rinst.add_argument(
        "names",
        nargs="*",
        help="install only these, on purpose: one offered before (removed, or left out for "
        "a routine of your own) is installed again if its folder is absent",
    )
    rinst.add_argument(
        "--dry-run", action="store_true", help="print the same lines and write nothing"
    )
    rinst.add_argument(
        "--update",
        action="store_true",
        help="what ./bin/install runs: in a home in use, migrate the state database, then "
        "install as `mm setup` does (a scheduled one paused); a new home is left to "
        "`mm setup`. Always exits 0: a problem is one line",
    )
    rrm = rsub.add_parser(
        "remove",
        help="take a routine out of this home: its folder is moved aside, its history kept, "
        "and a shipped one stays removed",
    )
    rrm.add_argument("name")
    rshow = rsub.add_parser("show", help="one routine: its steps, inputs, view and last runs")
    rshow.add_argument("name")
    rshow.add_argument("--json", action="store_true")
    rnew = rsub.add_parser("new", help="scaffold a routine: a sample script, SKILL.md, a view")
    rnew.add_argument("name")
    rnew.add_argument("--title", required=True)
    rnew.add_argument("--goal", required=True)
    rrun = rsub.add_parser("run", help="run its scripts; stop at the first judgment step")
    rrun.add_argument("name")
    rrun.add_argument("--input", action="append", default=[], metavar="NAME=VALUE")
    rrun.add_argument("--json", action="store_true")
    usage_help = {
        "--tokens": "tokens the judgment used",
        "--cost": "what it cost, in US dollars",
        "--model": "the model that did it",
    }
    rcont = rsub.add_parser("continue", help="after a judgment step: run the rest")
    rcont.add_argument("run_id")
    rfin = rsub.add_parser("finish", help="close a run whose last step is the judgment")
    rfin.add_argument("run_id")
    rfin.add_argument("--output", type=Path, required=True, help="the run's output (JSON)")
    rfin.add_argument("--summary", required=True)
    for p in (rcont, rfin):
        p.add_argument("--tokens", type=int, default=None, help=usage_help["--tokens"])
        p.add_argument("--cost", type=float, default=None, help=usage_help["--cost"])
        p.add_argument("--model", default=None, help=usage_help["--model"])
        p.add_argument("--json", action="store_true")
    rruns = rsub.add_parser("runs", help="a routine's run history, newest first")
    rruns.add_argument("name")
    rruns.add_argument("--json", action="store_true")
    rsug = rsub.add_parser(
        "suggest", help="offer the user a routine on the deck for something they keep asking"
    )
    rsug.add_argument("--title", required=True)
    rsug.add_argument("--why", required=True, help="what the user keeps asking for")
    rsug.add_argument("--draft", type=Path, required=True, help="a draft routine.json")
    rdue = rsub.add_parser(
        "due",
        help="the scheduled routines due now (the session heartbeat calls this with --start)",
    )
    rdue.add_argument(
        "--start",
        action="store_true",
        help="start each due run like `mm routine run`, marked as scheduled",
    )
    rdue.add_argument("--json", action="store_true")
    for verb, what in (("pause", "stop"), ("resume", "restart")):
        rp = rsub.add_parser(verb, help=f"{what} a routine's schedule (routine.json is untouched)")
        rp.add_argument("name")
    rt.set_defaults(func=_cmd_routine)

    ws = sub.add_parser(
        "workstream",
        help="the pieces of work you coordinate with the user, as the Workstreams page shows",
    )
    wsub = ws.add_subparsers(dest="workstream_cmd", required=True)
    wsync = wsub.add_parser(
        "sync", help="upsert the whole set from a JSON file (keys, titles, summaries, links)"
    )
    wsync.add_argument("--file", type=Path, required=True)
    wlist = wsub.add_parser("list", help="every workstream, active first, and unsorted work")
    wlist.add_argument("--json", action="store_true")
    wshow = wsub.add_parser("show", help="one workstream: its tasks, items, links and messages")
    wshow.add_argument("key")
    wshow.add_argument("--json", action="store_true")
    ws.set_defaults(func=_cmd_workstream)

    ibx = sub.add_parser("inbox", help="Slack mentions waiting on the user's reply")
    isub = ibx.add_subparsers(dest="inbox_cmd", required=True)
    isync = isub.add_parser("sync", help="push the open mentions in from a JSON file")
    isync.add_argument("--file", type=Path, required=True)
    istat = isub.add_parser("status", help="record whether Slack could be reached")
    istat.add_argument(
        "--state", required=True, choices=["ok", "not_configured", "needs_auth", "error"]
    )
    istat.add_argument("--detail", default=None)
    idraft = isub.add_parser("draft", help="hand back the reply draft the user asked for")
    idraft.add_argument("id")
    idraft.add_argument("--file", type=Path, required=True)
    isent = isub.add_parser("sent", help="confirm the reply was posted")
    isent.add_argument("id")
    isent.add_argument("--ts", required=True, help="the Slack ts of the posted message")
    ipend = isub.add_parser("pending", help="drafts and sends the user is waiting on")
    ipend.add_argument("--json", action="store_true")
    ilist = isub.add_parser("list", help="the open mentions")
    ilist.add_argument("--json", action="store_true")
    ishow = isub.add_parser("show", help="one mention with its thread and draft")
    ishow.add_argument("id")
    ibx.set_defaults(func=_cmd_inbox)


# --------------------------------------------------------------------------- mm app


def _cmd_app(args: argparse.Namespace) -> int:
    from middle_manager import worker_process
    from middle_manager.command_center import routines, server, wake
    from middle_manager.config import app_policy
    from middle_manager.state import init_db

    if args.app_cmd in (None, "serve"):
        refused = worker_process.refusal("opening the Command Center")
        if refused:
            print(refused, file=sys.stderr)
            return 1
    if args.app_cmd == "serve":
        return _serve(args.port)
    if args.app_cmd == "demo":
        return _demo(args)
    conn = init_db()
    if args.app_cmd == "pending":
        rows = wake.pending(conn)
        wake.mark_seen(conn, [int(r["id"]) for r in rows])
        if args.json:
            print(
                json.dumps(
                    [{**dict(r), "payload": json.loads(r["payload"])} for r in rows], indent=2
                )
            )
            return 0
        if not rows:
            print("nothing from the browser waits on you")
            return 0
        for row in rows:
            print(wake.describe(row))
        return 0
    if args.app_cmd == "reply":
        try:
            row = wake.reply(conn, args.id, args.text)
        except (LookupError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"replied to #{row['id']}: {row['subject']}")
        print("the user reads your reply under their message")
        return 0
    if args.app_cmd == "ack":
        request = conn.execute("SELECT * FROM app_requests WHERE id = ?", (args.id,)).fetchone()
        if (
            request is not None
            and request["handled_at"] is None
            and request["kind"] in wake.CLOSED_BY_REPLY
        ):
            # Acking would hide the request from you while the user's comment still says
            # "Waiting on the manager"; the reply is what closes both.
            what = "a message" if request["kind"] == wake.APP_MESSAGE else "a comment"
            print(
                f"#{args.id} is {what}: it closes when you reply to it, so the user sees "
                f"the reply. Run: {request['ack']}",
                file=sys.stderr,
            )
            return 1
        try:
            row = wake.handle(conn, args.id, args.note)
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"handled #{row['id']}: {row['subject']}")
        if row["kind"] == wake.ROUTINE_RUN:
            run_id = json.loads(row["payload"] or "{}").get("run")
            try:
                dropped = routines.set_aside(conn, str(run_id), args.note) if run_id else None
            except routines.RoutineError:
                dropped = None
            if dropped is not None:
                print(
                    f"routine run {dropped['run_id']} closed without its judgment step; "
                    "its schedule can start a fresh run"
                )
        from middle_manager.command_center import inbox

        released = inbox.release(conn, row)
        if released:
            print(released)
        note = (args.note or "").strip()
        if note and row["kind"] == wake.CARD_ANSWERED:
            print(f"the user sees: {note}")
        elif note:
            print("note kept for the record; the user's pages show one only beside a card")
        elif row["kind"] == wake.CARD_ANSWERED:
            print(
                "no --note: the user's Answered view says you handled it but not what you did; "
                'next time add --note "<what you did>"'
            )
        return 0
    policy = app_policy()
    url = server.url(policy.port)
    print(url)
    if not policy.enabled:
        from middle_manager.config import app_off_reason

        print(f"the Command Center is off: {app_off_reason()}")
        return 0
    if not server.is_running(policy.port):
        print(
            "not running: start the supervisor (`mm supervisor start`), which runs it, "
            "or `mm app serve` in the foreground"
        )
        return 0
    if args.no_open:
        return 0
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:  # noqa: BLE001 - opening a browser is a courtesy; the URL is printed
        pass
    return 0


def _serve(port: int | None) -> int:
    from middle_manager.command_center import server

    app = server.from_config(**({"port": port} if port is not None else {}))
    try:
        httpd = server.make_server(app)
    except OSError as exc:
        print(f"cannot listen on {server.HOST}:{app.port}: {exc}", file=sys.stderr)
        return 1
    print(f"Command Center at {server.url(app.port)} (Ctrl-C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def _demo(args: argparse.Namespace) -> int:
    import os
    import tempfile

    home = args.home or Path(tempfile.mkdtemp(prefix="mm-demo-")) / ".mm"
    home = home.expanduser().resolve()
    if home.exists() and any(home.iterdir()):
        print(f"refusing to seed {home}: it is not empty", file=sys.stderr)
        return 1
    home.mkdir(parents=True, exist_ok=True)
    os.environ["MM_HOME"] = str(home)
    from middle_manager.command_center import demo

    demo.seed(home)
    port = args.port or 7718
    print(f"seeded a demo home at {home}")
    print(f"see it: MM_HOME={home} ./bin/mm app serve --port {port}")
    if args.serve:
        return _serve(port)
    return 0


# --------------------------------------------------------------------------- mm doc


def _print_earlier(conn, row) -> None:
    """Say which comments on a revised document no longer have their part on the page."""
    from middle_manager.command_center import docs

    anchors = docs.page_of(row)[1]
    gone = [c for c in docs.comments(conn, row["key"]) if docs.place(c, anchors) is None]
    if gone:
        print(
            f"{len(gone)} comment(s) are on an earlier version now: "
            + ", ".join(f"#{c['id']} on {docs.where(c)}" for c in gone)
        )


def _cmd_doc(args: argparse.Namespace) -> int:
    from middle_manager.command_center import docs, server
    from middle_manager.config import app_policy
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.doc_cmd == "add":
            text = args.file.read_text(encoding="utf-8")
            fmt = args.format or docs.detect_format(args.file, text)
            row, changed = docs.add(
                conn, key=args.key, title=args.title, text=text, fmt=fmt, kind=args.kind
            )
            verb = "added" if row["revision"] == 1 else f"revised (revision {row['revision']})"
            if row["kind"] == docs.DOCUMENT:
                parts = len(docs.page_of(row)[1])
                print(f"document {row['key']} {verb}: one page, {parts} part(s) to comment on")
                if row["revision"] > 1:
                    print("changed: " + ("the page" if changed else "nothing"))
                    _print_earlier(conn, row)
            else:
                count = len(docs.sections(row))
                print(f"proposal {row['key']} {verb}: {count} section(s)")
                if row["revision"] > 1:
                    print("changed: " + (", ".join(changed) if changed else "nothing"))
            area = docs.area(row["kind"])
            print(server.show_the_user(server.url(app_policy().port), f"/{area}/{row['key']}"))
            return 0
        if args.doc_cmd == "list":
            rows = docs.list_docs(conn)
            if args.json:
                print(
                    json.dumps(
                        [
                            {
                                "key": r["key"],
                                "title": r["title"],
                                "kind": r["kind"],
                                "revision": r["revision"],
                                "viewed_revision": r["viewed_revision"],
                                "open_comments": docs.unresolved_count(conn, r["id"]),
                                "updated_at": r["updated_at"],
                            }
                            for r in rows
                        ],
                        indent=2,
                    )
                )
                return 0
            if not rows:
                print("no proposals or documents")
            for r in rows:
                seen = (
                    "not opened yet"
                    if not r["viewed_revision"]
                    else f"read r{r['viewed_revision']}"
                )
                print(
                    f"{r['key']} [{r['kind']}] r{r['revision']} ({seen}, "
                    f"{docs.unresolved_count(conn, r['id'])} open comment(s)): {r['title']}"
                )
            return 0
        if args.doc_cmd == "comments":
            rows = docs.comments(conn, args.key, unread=args.unread, mark_read=True)
            if args.json:
                print(json.dumps([dict(r) for r in rows], indent=2))
                return 0
            if not rows:
                print("no new comments" if args.unread else "no comments")
            for r in rows:
                state = f"resolved: {r['resolution']}" if r["resolved_at"] else "open"
                print(
                    f"#{r['id']} on {docs.where(r)} (r{r['revision']}, {r['created_at']}) [{state}]"
                )
                print(f"    {r['body']}")
            return 0
        if args.doc_cmd == "export":
            from middle_manager.command_center import export

            text = export.export_doc(
                conn, args.key, comments=args.with_comments, embed_maps=not args.no_maps
            )
            path = export.write(args.out or export.default_path(args.key), text)
            noun = docs.noun_of(docs.get(conn, args.key))
            print(f"{noun} {args.key} exported: {path.resolve()}")
            print("read it before you share it: it opens offline, without the app")
            return 0
        if args.doc_cmd == "resolve":
            docs.resolve(conn, args.key, args.comment_id, args.note)
            comment = conn.execute(
                "SELECT * FROM doc_comments WHERE id = ?", (args.comment_id,)
            ).fetchone()
            print(
                f"comment #{args.comment_id} on {docs.where(comment)} in {args.key} resolved; "
                "the user sees your reply with it"
            )
            return 0
    except (docs.DocError, OSError, UnicodeDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 2


# --------------------------------------------------------------------------- mm map


def _map_summary(conn, row) -> dict:
    from middle_manager.command_center import maps

    spec = maps.spec_of(row)
    return {
        "key": row["key"],
        "title": row["title"],
        "revision": row["revision"],
        "viewed_revision": row["viewed_revision"],
        "nodes": len(spec["nodes"]),
        "changed_since_viewed": sorted(maps.changed_since_viewed(row)),
        "open_decisions": maps.open_decisions(conn, row),
        "open_comments": maps.unresolved_count(conn, row["id"]),
        "updated_at": row["updated_at"],
    }


def _cmd_map(args: argparse.Namespace) -> int:
    from middle_manager.command_center import maps, server
    from middle_manager.config import app_policy
    from middle_manager.state import init_db

    conn = init_db()
    base = server.url(app_policy().port).rstrip("/")
    try:
        if args.map_cmd == "add":
            try:
                spec = json.loads(args.file.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise maps.MapError(f"{args.file} is not valid JSON: {exc}") from exc
            row, changed, notes = maps.add(conn, spec)
            data = maps.spec_of(row)
            decisions = sum(1 for n in data["nodes"] if n.get("decision"))
            verb = "added" if row["revision"] == 1 else f"revised (revision {row['revision']})"
            print(
                f"map {row['key']} {verb}: {len(data['nodes'])} node(s), "
                f"{len(data['edges'])} edge(s), {decisions} decision(s) on the deck"
            )
            if row["revision"] > 1:
                titles = {n["id"]: n["title"] for n in data["nodes"]}
                print("changed: " + (", ".join(titles[c] for c in changed) or "nothing"))
            for note in notes:
                print(f"note: {note}")
            print(server.show_the_user(base, f"/maps/{row['key']}"))
            return 0
        if args.map_cmd == "list":
            rows = maps.list_maps(conn)
            if args.json:
                print(json.dumps([_map_summary(conn, r) for r in rows], indent=2))
                return 0
            if not rows:
                print("no maps")
            for r in rows:
                d = _map_summary(conn, r)
                seen = (
                    "not opened yet"
                    if not d["viewed_revision"]
                    else f"read r{d['viewed_revision']}"
                )
                print(
                    f"{d['key']} r{d['revision']} ({seen}, {d['open_decisions']} open "
                    f"decision(s), {d['open_comments']} open comment(s)): {d['title']}"
                )
            return 0
        if args.map_cmd == "show":
            row = maps.get(conn, args.key)
            spec = maps.spec_of(row)
            rows = maps.layout(spec)
            cards = maps.decision_cards(conn, row)
            changed = maps.changed_since_viewed(row)
            if args.json:
                out = {
                    **_map_summary(conn, row),
                    "url": f"{base}/maps/{row['key']}",
                    "spec": spec,
                    "rows": rows,
                    "cards": {
                        nid: {"key": c["key"], "status": c["status"], "answer": c["answer"]}
                        for nid, c in cards.items()
                    },
                }
                print(json.dumps(out, indent=2))
                return 0
            print(f"{spec['title']}  (map {row['key']}, revision {row['revision']})")
            for para in spec["summary"]:
                print(f"  {para}")
            status = {s["id"]: s for s in spec["statuses"]}
            titles = {n["id"]: n["title"] for n in spec["nodes"]}
            for lane in spec["lanes"]:
                print(f"\n{lane['title']}")
                members = [n for n in spec["nodes"] if n["lane"] == lane["id"]]
                for n in sorted(members, key=lambda n: rows[n["id"]]):
                    marks = []
                    if n["id"] in changed:
                        marks.append("changed")
                    if n["id"] in cards:
                        c = cards[n["id"]]
                        marks.append(
                            f"decision {c['status']}"
                            + (
                                f": {c['answer'] or c['written']}"
                                if c["answer"] or c["written"]
                                else ""
                            )
                        )
                    tail = f" [{', '.join(marks)}]" if marks else ""
                    print(f"  {n['id']}: {n['title']} ({status[n['status']]['label']}){tail}")
            if spec["edges"]:
                print("\nedges:")
                for e in spec["edges"]:
                    print(
                        f"  {titles[e['from']]} -> {titles[e['to']]}: {e['reason']} ({e['kind']})"
                    )
            for w in spec["walks"]:
                print(f"walk {w['id']} ({w['mode']}): {' -> '.join(titles[p] for p in w['path'])}")
            print("\n" + server.show_the_user(base, f"/maps/{row['key']}"))
            return 0
        if args.map_cmd == "comments":
            row = maps.get(conn, args.key)
            rows = maps.comments(conn, args.key, unread=args.unread, mark_read=True)
            if args.json:
                print(json.dumps([dict(r) for r in rows], indent=2))
                return 0
            if not rows:
                print("no new comments" if args.unread else "no comments")
            for r in rows:
                state = f"resolved: {r['resolution']}" if r["resolved_at"] else "open"
                print(f"#{r['id']} on {r['node']} (r{r['revision']}, {r['created_at']}) [{state}]")
                print(f"    {r['body']}")
                print(f"    {base}{maps.node_url(row['key'], r['node'])}")
            return 0
        if args.map_cmd == "export":
            from middle_manager.command_center import export

            text = export.export_map(conn, args.key)
            path = export.write(args.out or export.default_path(args.key, kind="map"), text)
            print(f"map {args.key} exported: {path.resolve()}")
            print("read it before you share it: it opens offline, without the app")
            return 0
        if args.map_cmd == "resolve":
            maps.resolve(conn, args.key, args.comment_id, args.note)
            print(f"comment #{args.comment_id} on {args.key} resolved; the reply shows under it")
            return 0
    except (maps.MapError, OSError, UnicodeDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 2


# --------------------------------------------------------------------------- mm routine


def _run_dict(row) -> dict:
    from middle_manager.command_center import routines

    out = {k: row[k] for k in row.keys() if k not in ("steps", "inputs")}  # noqa: SIM118
    out["steps"] = routines.steps_of(row)
    out["inputs"] = json.loads(row["inputs"] or "{}")
    out["trigger"] = "scheduled" if row["started_by"] == "schedule" else "manual"
    return out


def _schedule_text(conn, routine) -> str | None:
    """One routine's schedule in plain words with its next run, or None without one."""
    from middle_manager.command_center import routines

    schedule = routine.manifest.get("schedule")
    if not schedule:
        return None
    status = routines.due_status(conn, routine)
    tz = routines.schedule_zone(schedule)
    return f"{status['schedule']}. {routines.schedule_words(status, tz)}."


def _schedule_dict(conn, routine) -> dict | None:
    from middle_manager.command_center import routines

    if not routine.manifest.get("schedule"):
        return None
    status = routines.due_status(conn, routine)
    tz = routines.schedule_zone(routine.manifest["schedule"])
    return {
        "words": status["schedule"],
        "state": routines.schedule_words(status, tz),
        "paused": status["paused"],
        "due": status["due"],
        "next_at": status["next_at"],
        "every": routine.manifest["schedule"]["every"],
        "between": routine.manifest["schedule"]["between"],
        "inputs": routine.manifest["schedule"]["inputs"],
    }


def _cmd_due(conn, args: argparse.Namespace, base: str) -> int:
    from middle_manager.command_center import routines, server

    routines.record_heartbeat()
    notes = routines.unsaid_losses()
    if not args.json:
        for note in notes:
            print(note)
    if not args.start:
        due = routines.due_now(conn)
        if args.json:
            print(json.dumps({"due": due, **({"notes": notes} if notes else {})}, indent=2))
            return 0
        if not due:
            print("nothing is due")
        for d in due:
            print(f"{d['name']}: due now ({d['schedule']}). {_last_words(d)}")
        return 0
    results = routines.start_due(conn)
    if args.json:
        out = []
        for item in results:
            entry = {k: v for k, v in item.items() if k != "row"}
            row = item.get("row")
            if row is not None:
                entry["run"] = _run_dict(row)
                if row["status"] == "waiting":
                    entry["judgment"] = routines.judgment_brief(routines.load(row["routine"]), row)
            out.append(entry)
        print(json.dumps({"started": out, **({"notes": notes} if notes else {})}, indent=2))
        return 0
    if not results:
        print("nothing is due")
    for item in results:
        print(f"{item['name']} ({item['schedule']}):")
        if "error" in item:
            print(f"  could not start: {item['error']}")
            continue
        row = item["row"]
        if row["status"] == "waiting":
            brief = routines.judgment_brief(routines.load(row["routine"]), row)
            print("  " + routines.describe_wait(brief).replace("\n", "\n  "))
        elif row["status"] == "succeeded":
            print(f"  run {row['run_id']} succeeded: {row['summary']}")
        else:
            print(f"  run {row['run_id']} {row['status']}: {row['error'] or row['summary']}")
            print(f"  logs: {Path(row['run_dir']) / 'logs'}")
        shown = server.show_the_user(base, f"/routines/{row['routine']}")
        print("  " + shown.replace("\n", "\n  "))
    return 0


def _last_words(status: dict) -> str:
    from middle_manager.command_center import routines

    routine = routines.load(status["name"])
    tz = routines.schedule_zone(routine.manifest.get("schedule"))
    return routines.last_run_words(status, tz) + "."


def _print_run(row, routine, as_json: bool) -> None:
    from middle_manager.command_center import routines

    if as_json:
        out = _run_dict(row)
        if row["status"] == "waiting":
            out["judgment"] = routines.judgment_brief(routine, row)
        print(json.dumps(out, indent=2))
        return
    if row["status"] == "waiting":
        print(routines.describe_wait(routines.judgment_brief(routine, row)))
        return
    seconds = row["duration_s"] or 0
    if row["status"] == "succeeded":
        print(f"run {row['run_id']} succeeded in {seconds:.1f} s: {row['summary']}")
        print(f"output: {row['output_path']}")
    else:
        print(f"run {row['run_id']} {row['status']}: {row['error'] or row['summary']}")
        print(f"logs: {Path(row['run_dir']) / 'logs'}")


def _cmd_routine_update() -> int:
    """`mm routine install --update`: the step ./bin/install runs, on the home it updates.

    The same step `mm setup` runs, after the state database is migrated: every
    shipped routine the home lacks and was never offered is installed, a scheduled
    one paused, one line each. A new home is left to `mm setup`, which switches a
    shipped schedule on there. It never fails the install: a problem is one line.
    """
    from middle_manager import cli as mm_cli

    try:
        if mm_cli._home_is_new():
            print("routines: a new home; `mm setup` installs the shipped routines")
            return 0
        from middle_manager.state import init_db

        init_db().close()  # the migration, before anything reads or records the ledger
    except Exception as exc:  # noqa: BLE001 - this step never fails the install
        detail = str(exc).replace("\n", " ") or type(exc).__name__
        print(f"routines: the shipped routines were not checked: {detail}")
        return 0
    mm_cli._setup_shipped_routines(new_home=False)
    return 0


def _cmd_routine_install(args: argparse.Namespace) -> int:
    """`mm routine install`: never switches a schedule on, and a dry run creates nothing."""
    from middle_manager.command_center import routine_templates

    if args.update:
        if args.names or args.dry_run:
            print("error: --update takes no names and no --dry-run", file=sys.stderr)
            return 2
        return _cmd_routine_update()
    outcomes = routine_templates.install(dry_run=args.dry_run, names=args.names or None)
    if not outcomes:
        print("Middle Manager ships no routines yet")
    for outcome in outcomes:
        print(f"{'dry run: ' if args.dry_run else ''}routine {outcome.line}")
    # A template that did not install is its line; the home being in the way is a failure.
    return 1 if any(o.action == "blocked" for o in outcomes) else 0


def _cmd_routine(args: argparse.Namespace) -> int:
    from middle_manager.command_center import routines, server
    from middle_manager.config import app_policy
    from middle_manager.state import init_db

    if args.routine_cmd == "install":
        try:
            return _cmd_routine_install(args)
        except routines.RoutineError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    conn = init_db()
    base = server.url(app_policy().port).rstrip("/")
    try:
        cmd = args.routine_cmd
        if cmd == "list":
            from middle_manager.command_center import routine_templates

            found = routines.list_routines()
            if args.json:
                out = []
                for name, routine, problem in found:
                    last = routines.runs_of(conn, name, 1)
                    out.append(
                        {
                            "name": name,
                            "title": routine.title if routine else None,
                            "problem": problem,
                            "last_run": _run_dict(last[0]) if last else None,
                            "schedule": _schedule_dict(conn, routine) if routine else None,
                            "shipped": routine_templates.origin(routines.routines_dir() / name),
                        }
                    )
                print(json.dumps(out, indent=2))
                return 0
            if not found:
                print(f"no routines (they live in {routines.routines_dir()})")
            for name, routine, problem in found:
                if routine is None:
                    print(f"{name}: cannot load: {problem}")
                    continue
                last = routines.runs_of(conn, name, 1)
                tail = (
                    f"last run {last[0]['status']} {last[0]['started_at']}" if last else "never run"
                )
                print(f"{name}: {routine.title} ({tail})")
                came = routine_templates.origin(routine.folder)
                if came:
                    since = str(came.get("installed_at", ""))[:10]
                    print(
                        f"  shipped with Middle Manager (template {came['template']}, "
                        f"version {str(came.get('digest', ''))[:12]}, installed {since})"
                    )
                words = _schedule_text(conn, routine)
                if words:
                    print(f"  {words}")
            return 0
        if cmd == "due":
            return _cmd_due(conn, args, base)
        if cmd == "remove":
            from middle_manager.command_center import routine_templates

            for line in routine_templates.remove(conn, args.name):
                print(line)
            return 0
        if cmd in ("pause", "resume"):
            routine = routines.load(args.name)
            paused = cmd == "pause"
            changed = routines.set_paused(routine, paused, by="cli")
            state = "paused" if paused else "active"
            print(
                f"{routine.name} {'is now' if changed else 'was already'} {state}. "
                f"{_schedule_text(conn, routine)}"
            )
            print(server.show_the_user(base, f"/routines/{routine.name}"))
            return 0
        if cmd == "new":
            routine = routines.scaffold(args.name, args.title, args.goal)
            print(f"routine {routine.name} scaffolded at {routine.folder}")
            print(
                "next: write scripts/ and SKILL.md so they do the real work, then "
                f"`mm routine run {routine.name}`"
            )
            print(server.show_the_user(base, f"/routines/{routine.name}"))
            return 0
        if cmd == "show":
            routine = routines.load(args.name)
            rows = routines.runs_of(conn, routine.name, 5)
            if args.json:
                print(
                    json.dumps(
                        {
                            "name": routine.name,
                            "folder": str(routine.folder),
                            "manifest": routine.manifest,
                            "url": f"{base}/routines/{routine.name}",
                            "runs": [_run_dict(r) for r in rows],
                            "schedule": _schedule_dict(conn, routine),
                        },
                        indent=2,
                    )
                )
                return 0
            m = routine.manifest
            print(f"{m['title']}  (routine {routine.name}, {routine.folder})")
            print(f"  {m['goal']}")
            eff = m["efficiency"]
            print(f"  expected {eff['expected_seconds']} s; judgment tier {eff['model_tier']}")
            words = _schedule_text(conn, routine)
            print(f"  schedule: {words}" if words else "  schedule: none, it runs when started")
            for i in m["inputs"]:
                default = "" if i["default"] is None else f" = {i['default']!r}"
                print(f"  input {i['name']} ({i['type']}){default}")
            for n, s in enumerate(m["steps"], 1):
                if s["type"] == "script":
                    print(f"  {n}. {s['id']}: script `{' '.join(s['run'])}` ({s['timeout']} s)")
                else:
                    print(f"  {n}. {s['id']}: judgment, {s['input']} -> {s['output']}")
            kinds = ", ".join(sec["type"] for sec in m["view"]["sections"])
            print(f"  view: {kinds}")
            for r in rows:
                print(f"  run {r['run_id']} {r['status']}: {r['summary'] or r['error'] or ''}")
            print(server.show_the_user(base, f"/routines/{routine.name}"))
            return 0
        if cmd == "run":
            routine = routines.load(args.name)
            given = routines.parse_assignments(args.input)
            row = routines.start_run(conn, routine, given, started_by="cli")
            row = routines.advance(conn, row["run_id"])
            _print_run(row, routine, args.json)
            return 0 if row["status"] != "failed" else 1
        if cmd in ("continue", "finish"):
            usage = {"tokens": args.tokens, "cost": args.cost, "model": args.model}
            if cmd == "continue":
                row = routines.continue_run(conn, args.run_id, **usage)
            else:
                row = routines.finish_run(
                    conn, args.run_id, output=args.output, summary=args.summary, **usage
                )
            _print_run(row, routines.load(row["routine"]), args.json)
            return 0 if row["status"] != "failed" else 1
        if cmd == "runs":
            routines.load(args.name)
            rows = routines.runs_of(conn, args.name)
            if args.json:
                print(json.dumps([_run_dict(r) for r in rows], indent=2))
                return 0
            if not rows:
                print("no runs yet")
            for r in rows:
                seconds = f"{r['duration_s']:.1f} s" if r["duration_s"] is not None else "-"
                cost = f" ${r['cost']:.4f}" if r["cost"] else ""
                tokens = f" {r['tokens']} tokens" if r["tokens"] else ""
                print(
                    f"{r['run_id']} [{r['status']}] by {r['started_by']}, {seconds}{tokens}{cost}: "
                    f"{r['summary'] or r['error'] or ''}"
                )
            return 0
        if cmd == "suggest":
            try:
                draft = json.loads(args.draft.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise routines.RoutineError(f"{args.draft} is not valid JSON: {exc}") from exc
            key, verb = routines.suggest(conn, title=args.title, why=args.why, draft=draft)
            print(f"{verb}: card {key} is on the deck (Create it, Not now, Never for this)")
            print(server.show_the_user(base, f"/#card={key}"))
            return 0
    except (routines.RoutineError, OSError, UnicodeDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # deck.CardError from suggest
        from middle_manager import deck

        if isinstance(exc, deck.CardError):
            print(str(exc), file=sys.stderr)
            return 1
        raise
    return 2


# --------------------------------------------------------------------------- mm inbox


def _cmd_workstream(args: argparse.Namespace) -> int:
    from middle_manager.command_center import workstreams
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.workstream_cmd == "sync":
            try:
                data = json.loads(args.file.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise workstreams.WorkstreamError(f"{args.file} is not valid JSON: {exc}") from exc
            specs, retire_missing = workstreams.parse_sync(data)
            counts = workstreams.sync(conn, specs, retire_missing=retire_missing)
            print(
                f"synced: {counts['added']} new, {counts['updated']} updated, "
                f"{counts['unchanged']} unchanged, {counts['retired']} retired"
            )
            for ref in counts["missing"]:
                print(f"warning: {ref} is not in state (kept; it shows as not found)")
            ctx = workstreams.Context(conn)
            left = workstreams.unsorted(ctx)
            if left:
                n = len(left.tasks) + len(left.items)
                print(f"{n} open item(s) are in no workstream yet: `mm workstream list`")
            return 0
        ctx = workstreams.Context(conn)
        if args.workstream_cmd == "list":
            every = workstreams.all_workstreams(ctx)
            every.sort(key=lambda w: (w.retired, not w.active))
            left = workstreams.unsorted(ctx)
            if args.json:
                print(
                    json.dumps(
                        {
                            "workstreams": [w.to_dict() for w in every],
                            "unsorted": left.to_dict(),
                        },
                        indent=2,
                    )
                )
                return 0
            if not every:
                print("no workstreams yet: `mm workstream sync --file ws.json`")
            for w in every:
                print(workstreams.describe(w))
            if left:
                print("unsorted (open, in no workstream):")
                for t in left.tasks:
                    print(f"  task {t.id} [{t.status}] {t.title}")
                for i in left.items:
                    print(f"  {i.kind} {i.ref} [{i.state}] {i.label}")
            return 0
        if args.workstream_cmd == "show":
            ws = workstreams.get(ctx, args.key)
            if ws is None:
                print(f"no workstream {args.key!r} (see `mm workstream list`)", file=sys.stderr)
                return 1
            print(json.dumps(ws.to_dict(), indent=2) if args.json else workstreams.show(ws))
            return 0
    except workstreams.WorkstreamError as exc:
        print(f"workstream: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 2


def _cmd_inbox(args: argparse.Namespace) -> int:
    from middle_manager.command_center import inbox
    from middle_manager.config import app_policy
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.inbox_cmd == "sync":
            try:
                data = json.loads(args.file.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise inbox.InboxError(f"{args.file} is not valid JSON: {exc}") from exc
            mentions, complete, users = inbox.parse_sync(data)
            counts = inbox.sync(conn, mentions, complete=complete, users=users)
            print(
                f"synced: {counts['added']} new, {counts['updated']} updated, "
                f"{counts['dropped']} dropped; {inbox.open_count(conn)} waiting on a reply"
            )
            waiting = inbox.pending(conn)
            if waiting:
                print(f"{len(waiting)} draft or send request(s) wait on you: `mm inbox pending`")
            return 0
        if args.inbox_cmd == "status":
            inbox.set_status(conn, args.state, args.detail)
            st = inbox.status(conn, app_policy().check_minutes)
            print(f"slack: {args.state}")
            if st["instructions"]:
                print(f"the app tells the user: {st['instructions']}")
            return 0
        if args.inbox_cmd == "draft":
            inbox.write_draft(conn, args.id, args.file.read_text(encoding="utf-8"))
            print(f"draft for {args.id} is in the app for the user to edit and send")
            return 0
        if args.inbox_cmd == "sent":
            inbox.mark_sent(conn, args.id, args.ts)
            print(f"{args.id} marked sent ({args.ts})")
            return 0
        if args.inbox_cmd == "pending":
            rows = inbox.pending(conn)
            if args.json:
                print(json.dumps([_pending_dict(r) for r in rows], indent=2))
                return 0
            if not rows:
                print("no draft or send requests wait on you")
            for r in rows:
                d = _pending_dict(r)
                if d["wants"] == "send":
                    print(f"{r['id']}: SEND to channel {r['channel_id']} thread {r['ts']}:")
                    print(f"    {json.dumps(r['send_text'])}")
                    print(f"    then: mm inbox sent {r['id']} --ts <ts of the sent message>")
                else:
                    print(f"{r['id']}: DRAFT a reply to {r['sender']} ({r['permalink'] or ''})")
                    print(f"    then: mm inbox draft {r['id']} --file draft.txt")
            return 0
        if args.inbox_cmd == "list":
            rows = inbox.open_items(conn)
            if args.json:
                print(json.dumps([{**dict(r), "phase": inbox.phase(r)} for r in rows], indent=2))
                return 0
            st = inbox.status(conn, app_policy().check_minutes)
            print(f"slack: {st['state']} (last sync {st['synced_ago']})")
            for r in rows:
                preview = " ".join((r["text"] or "").split())[:80]
                print(f"{r['id']} [{inbox.phase(r)}] {r['sender']}: {preview}")
            return 0
        if args.inbox_cmd == "show":
            r = inbox.get(conn, args.id)
            print(
                json.dumps(
                    {**dict(r), "thread": inbox.thread_of(r), "users": inbox.users_of(r)}, indent=2
                )
            )
            return 0
    except (inbox.InboxError, OSError, UnicodeDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 2


def _pending_dict(r) -> dict:
    return {
        "id": r["id"],
        "wants": "send" if r["send_requested_at"] else "draft",
        "channel_id": r["channel_id"],
        "thread_ts": r["ts"],
        "permalink": r["permalink"],
        "sender": r["sender"],
        "sender_id": r["sender_id"],
        "text": r["send_text"] if r["send_requested_at"] else None,
        "requested_at": r["send_requested_at"] or r["draft_requested_at"],
    }
