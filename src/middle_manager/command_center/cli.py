"""``mm app``, ``mm doc`` and ``mm inbox``: the command surface of the Command Center."""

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
    asub = app.add_subparsers(dest="app_cmd")
    serve = asub.add_parser("serve", help="run the Command Center in the foreground")
    serve.add_argument("--port", type=int, default=None, help="default: [app] port in config")
    pend = asub.add_parser(
        "pending", help="what the user asked for in the browser that the manager has not handled"
    )
    pend.add_argument("--json", action="store_true")
    ack = asub.add_parser("ack", help="mark a browser request handled")
    ack.add_argument("id", type=int)
    ack.add_argument("--note", default=None)
    demo = asub.add_parser("demo", help="seed a throwaway home with sample state to look at")
    demo.add_argument("--home", type=Path, default=None, help="default: a new temp directory")
    demo.add_argument("--serve", action="store_true", help="then serve it in the foreground")
    demo.add_argument("--port", type=int, default=None)
    app.set_defaults(func=_cmd_app)

    doc = sub.add_parser("doc", help="proposals for the user to read and comment on")
    dsub = doc.add_subparsers(dest="doc_cmd", required=True)
    dadd = dsub.add_parser("add", help="add a proposal, or revise it (same key)")
    dadd.add_argument("--key", required=True)
    dadd.add_argument("--title", required=True)
    dadd.add_argument("--file", type=Path, required=True, help="Markdown or HTML")
    dadd.add_argument("--format", choices=["markdown", "html"], default=None)
    dlist = dsub.add_parser("list", help="every proposal, newest first")
    dlist.add_argument("--json", action="store_true")
    dcom = dsub.add_parser("comments", help="the user's comments on a proposal")
    dcom.add_argument("key")
    dcom.add_argument("--unread", action="store_true", help="only new ones (marks them read)")
    dcom.add_argument("--json", action="store_true")
    dres = dsub.add_parser("resolve", help="reply to a comment; the reply shows under it")
    dres.add_argument("key")
    dres.add_argument("comment_id", type=int)
    dres.add_argument("--note", required=True)
    doc.set_defaults(func=_cmd_doc)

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
    from middle_manager.command_center import server, wake
    from middle_manager.config import app_policy
    from middle_manager.state import init_db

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
    if args.app_cmd == "ack":
        try:
            row = wake.handle(conn, args.id, args.note)
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"handled #{row['id']}: {row['subject']}")
        return 0
    policy = app_policy()
    url = server.url(policy.port)
    print(url)
    if not policy.enabled:
        print("the Command Center is turned off ([app] enabled = false in config.toml)")
        return 0
    if not server.is_running(policy.port):
        print(
            "not running: start the supervisor (`mm supervisor start`), which runs it, "
            "or `mm app serve` in the foreground"
        )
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


def _cmd_doc(args: argparse.Namespace) -> int:
    from middle_manager.command_center import docs, server
    from middle_manager.config import app_policy
    from middle_manager.state import init_db

    conn = init_db()
    try:
        if args.doc_cmd == "add":
            text = args.file.read_text(encoding="utf-8")
            fmt = args.format or docs.detect_format(args.file, text)
            row, changed = docs.add(conn, key=args.key, title=args.title, text=text, fmt=fmt)
            verb = "added" if row["revision"] == 1 else f"revised (revision {row['revision']})"
            print(f"proposal {row['key']} {verb}: {len(docs.sections(row))} section(s)")
            if row["revision"] > 1:
                print("changed: " + (", ".join(changed) if changed else "nothing"))
            print(f"show the user: {server.url(app_policy().port)}proposals/{row['key']}")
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
                print("no proposals")
            for r in rows:
                seen = (
                    "not opened yet"
                    if not r["viewed_revision"]
                    else f"read r{r['viewed_revision']}"
                )
                print(
                    f"{r['key']} r{r['revision']} ({seen}, "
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
                    f"#{r['id']} on {r['section']} (r{r['revision']}, {r['created_at']}) [{state}]"
                )
                print(f"    {r['body']}")
            return 0
        if args.doc_cmd == "resolve":
            docs.resolve(conn, args.key, args.comment_id, args.note)
            print(f"comment #{args.comment_id} on {args.key} resolved; the reply shows under it")
            return 0
    except (docs.DocError, OSError, UnicodeDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 2


# --------------------------------------------------------------------------- mm inbox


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
