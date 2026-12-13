"""Keep private information out of changes contributed back to Middle Manager.

Middle Manager is public. An installation, though, works on its user's private
repositories, so the agents improving mm learn private names along the way and
can write them into a comment, a test or a commit message: on 2026-11-20 one
wrote "a seven-line commit in <a private repository>" into a docstring. This
module finds those leaks before they are committed.

Two kinds of finding:

- **What this installation knows is private.** Every registered repository's name
  and its owner (organization or workspace) and non-public host, the git user's
  name and email, the home directory, and any term listed one per line in
  ``<MM_HOME>/hygiene/private-terms.txt`` (company names, product names, ticket
  prefixes). Nothing of this is stored in the repository.
- **What is private anywhere.** Email addresses outside a short allowlist, and
  absolute paths into a user's home directory.

A third kind is about paths, not text: **local state is never committed.**
Anything under ``.mm/``, and any file of a routine (a folder under a
``routines/`` directory that holds a ``routine.json``), is refused even when
``.gitignore`` was bypassed with ``git add -f``. A user's routines are local to
the installation that made them. The routines Middle Manager ships are templates
under ``src/middle_manager/routine_templates/<name>/`` (see
:mod:`middle_manager.command_center.routine_templates`), and there only a
template's own files pass: ``routine.json``, ``SKILL.md``, ``view.html`` and
``scripts/``. A ``state/`` or ``runs/`` folder (at the top or under ``scripts/``),
a database file, or any other file is what a routine copied out of a home
carries, and is refused. A template's added lines
are also refused a host name (in a link, after ``user@``, or a dotted name on its
own) that is not a public forge, a reserved example domain or this machine.

Only added lines are read, so existing text never blocks a commit. Text that
leaves the installation another way, such as an issue's title and body or a
pull request description, is checked whole with ``--text-file``. A line that
must keep a match on purpose carries ``hygiene: allow`` and is skipped.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from middle_manager import git_door
from middle_manager.paths import db_path, mm_home

#: Hosts anyone can see. A repository's owner on one of these is still private;
#: the host itself is not.
PUBLIC_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org", "sr.ht")

#: Email domains that are placeholders, never a person.
ALLOWED_EMAIL_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "localhost",
)

#: A no-reply address (an agent's co-author trailer, a forge's commit email) is a
#: system, not a person, whichever vendor it belongs to.
_NO_REPLY = re.compile(r"(?:^|[.+-])no-?reply(?:$|[.+-])")

#: Top-level domains reserved for examples and tests (RFC 2606).
RESERVED_TLDS = ("test", "example", "invalid", "localhost")

#: The user part of an SSH remote (``git@github.com:owner/repo``), not a person.
SSH_USERS = {"git", "hg", "ssh"}

#: Home-directory names used as placeholders in docs and tests.
PLACEHOLDER_USERS = {"me", "you", "user", "username", "runner", "example", "name", "<user>"}

#: Repository names too generic to be private on their own.
GENERIC_NAMES = {
    "main",
    "test",
    "tests",
    "docs",
    "demo",
    "app",
    "api",
    "web",
    "core",
    "site",
    "service",
    "services",
    "server",
    "client",
    "frontend",
    "backend",
    "source",
    "repo",
    "deep",
    "shallow",
}

#: A forge's own name is public even when a workspace or organization is called it.
_FORGE_BRANDS = {host.split(".")[0] for host in PUBLIC_HOSTS}

ALLOW_MARKER = "hygiene: allow"
MIN_TERM_LENGTH = 4

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
_HOME_PATH = re.compile(r"(?:/Users|/home)/([^/\s'\"`]+)/")
_URL = re.compile(
    r"^(?:[a-z+]+://)?(?:[^@/\s]+@)?(?P<host>[^:/\s]+)[:/](?P<owner>[^/\s]+)/(?P<name>[^/\s]+?)(?:\.git)?/?$"
)


@dataclass(frozen=True)
class Finding:
    where: str
    line: int
    match: str
    reason: str

    def render(self) -> str:
        return f"{self.where}:{self.line}: {self.match!r} ({self.reason})"


@dataclass(frozen=True)
class Term:
    text: str
    reason: str


def _is_public_host(host: str) -> bool:
    host = host.lower()
    return any(host == public or host.endswith("." + public) for public in PUBLIC_HOSTS)


def _url_parts(url: str | None) -> tuple[str, str, str] | None:
    if not url:
        return None
    match = _URL.match(url.strip())
    if not match:
        return None
    return match.group("host"), match.group("owner"), match.group("name")


def _git_config(key: str, cwd: str | None) -> str:
    # A hygiene check runs from wherever it is invoked, below the top level too,
    # and from a commit hook, whose staged changes are in the index git names
    # there (GIT_INDEX_FILE): these reads keep git's own variables.
    proc = git_door.run(["config", "--get", key], cwd=cwd, ceiling=False, keep_git_env=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _own_upstream(cwd: str | None) -> set[str]:
    """mm's own owner and name: they belong in its docs, so they never count."""
    parts = _url_parts(_git_config("remote.origin.url", cwd))
    return {parts[1].lower(), parts[2].lower()} if parts else set()


def _registered_repos() -> list[dict]:
    """Registered repositories, read without creating any state."""
    path = db_path()
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM repos").fetchall()
    except sqlite3.Error:
        return []
    keys = rows[0].keys() if rows else []
    return [{k: row[k] for k in keys} for row in rows]


def private_terms(cwd: str | None = None) -> list[Term]:
    """Every name this installation knows to be private, longest first."""
    own = _own_upstream(cwd)
    found: dict[str, Term] = {}

    def add(text: str | None, reason: str) -> None:
        if not text:
            return
        text = text.strip()
        key = text.lower()
        if (
            len(text) < MIN_TERM_LENGTH
            or key in GENERIC_NAMES
            or key in own
            or key in _FORGE_BRANDS
        ):
            return
        found.setdefault(key, Term(text, reason))

    for repo in _registered_repos():
        add(repo.get("name"), "a registered repository")
        for url in (repo.get("origin"), repo.get("forge_url")):
            parts = _url_parts(url)
            if not parts:
                continue
            host, owner, name = parts
            add(name, "a registered repository")
            add(owner, "a registered repository's owner")
            if not _is_public_host(host):
                add(host, "a registered repository's host")
    add(_git_config("user.email", cwd), "the git user's email")
    add(_git_config("user.name", cwd), "the git user's name")
    home = os.path.expanduser("~")
    if home not in ("", "~", "/"):
        add(home, "the home directory")
    terms_file = mm_home() / "hygiene" / "private-terms.txt"
    if terms_file.exists():
        for line in terms_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                add(line, "listed in hygiene/private-terms.txt")
    return sorted(found.values(), key=lambda t: -len(t.text))


def _term_pattern(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", re.IGNORECASE)


def scan_lines(lines: list[tuple[str, int, str]], terms: list[Term]) -> list[Finding]:
    """Findings in ``(where, line number, text)`` triples."""
    patterns = [(term, _term_pattern(term.text)) for term in terms]
    findings: list[Finding] = []
    for where, number, text in lines:
        if ALLOW_MARKER in text:
            continue
        for term, pattern in patterns:
            match = pattern.search(text)
            if match:
                findings.append(Finding(where, number, match.group(0), term.reason))
        for match in _EMAIL.finditer(text):
            domain = match.group(1).lower()
            user = match.group(0).split("@", 1)[0].lower()
            if user in SSH_USERS or domain.rsplit(".", 1)[-1] in RESERVED_TLDS:
                continue
            if _NO_REPLY.search(user) or any(_NO_REPLY.search(p) for p in domain.split(".")):
                continue
            if not any(domain == d or domain.endswith("." + d) for d in ALLOWED_EMAIL_DOMAINS):
                findings.append(Finding(where, number, match.group(0), "an email address"))
        for match in _HOME_PATH.finditer(text):
            if match.group(1).lower() not in PLACEHOLDER_USERS:
                findings.append(
                    Finding(where, number, match.group(0), "a path into a home directory")
                )
    unique: dict[tuple[str, int, str], Finding] = {}
    for finding in findings:
        unique.setdefault((finding.where, finding.line, finding.match.lower()), finding)
    return list(unique.values())


def added_lines(diff: str) -> list[tuple[str, int, str]]:
    """``(file, new line number, text)`` for every added line of a unified diff."""
    out: list[tuple[str, int, str]] = []
    current = "?"
    number = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = raw[4:].strip()
            current = path[2:] if path.startswith("b/") else path
            continue
        if raw.startswith("@@"):
            match = re.search(r"\+(\d+)", raw)
            number = int(match.group(1)) if match else 0
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            out.append((current, number, raw[1:]))
            number += 1
        elif not raw.startswith("-"):
            number += 1
    return out


class Unreadable(Exception):
    """git could not show what the check reads, so nothing was checked."""


def _read(args: list[str], cwd: str | None) -> str:
    """git's output for ``args``; :class:`Unreadable` when it fails or is cut at its limit.

    An empty answer from a failed read is not "nothing to check": the check would
    pass having read nothing.
    """
    proc = git_door.run(args, cwd=cwd, ceiling=False, keep_git_env=True)
    if proc.returncode != 0:
        said = (proc.stderr or "").strip().splitlines()
        raise Unreadable(
            f"git {args[0]} could not be read, so nothing was checked: "
            + (said[-1] if said else f"exit {proc.returncode}")
        )
    return proc.stdout


def diff_for(*, staged: bool, revision_range: str | None, cwd: str | None) -> str:
    args = ["diff", "--no-color", "--unified=0", "--no-ext-diff"]
    if revision_range:
        args.append(revision_range)
    elif staged:
        args.append("--cached")
    return _read(args, cwd)


def changed_paths(*, staged: bool, revision_range: str | None, cwd: str | None) -> list[str]:
    """The files a staged change or a revision range adds or modifies."""
    args = ["diff", "--name-only", "--no-renames", "--diff-filter=ACMR"]
    if revision_range:
        args.append(revision_range)
    elif staged:
        args.append("--cached")
    return [line for line in _read(args, cwd).splitlines() if line.strip()]


def _template_parts(path: str) -> tuple[str, ...] | None:
    """The path inside one shipped template's folder, or None when ``path`` is not in one."""
    from middle_manager.command_center.routine_templates import TEMPLATE_ROOT

    root = Path(TEMPLATE_ROOT).parts
    parts = Path(path).parts
    if parts[: len(root)] != root or len(parts) < len(root) + 2:
        return None
    return parts[len(root) + 1 :]


def local_state_findings(paths: list[str], cwd: str | None = None) -> list[Finding]:
    """Paths that are this installation's own state: ``.mm/``, routine folders, and
    anything in a shipped template's folder that is not a template's own file."""
    from middle_manager.command_center.routine_templates import is_template_file

    root = Path(cwd or ".")
    listed = set(paths)
    findings = []
    for path in paths:
        parts = Path(path).parts
        if ".mm" in parts:
            findings.append(Finding(path, 0, path, "local state under .mm/ is never committed"))
            continue
        inside = _template_parts(path)
        if inside is not None and not is_template_file(Path(*inside)):
            findings.append(
                Finding(
                    path,
                    0,
                    path,
                    "a shipped routine template holds only routine.json, SKILL.md, view.html "
                    "and scripts/; state/, runs/, databases and the rest belong to a user's "
                    "copy, never committed",
                )
            )
            continue
        for i, part in enumerate(parts[:-2]):
            if part != "routines":
                continue
            folder = Path(*parts[: i + 2])
            manifest = (folder / "routine.json").as_posix()
            if manifest in listed or (root / manifest).is_file():
                findings.append(
                    Finding(
                        path, 0, path, "a routine is local to its installation, never committed"
                    )
                )
                break
    return findings


#: Where a host name shows up: after any scheme (``HTTPS://`` too), after ``user@``
#: (``ssh deploy@build.example``), or on its own with three or more labels and a
#: common top-level domain (``"wiki.corp.com"`` in a script). A two-label name on
#: its own is too like a file name (``routine.json``) to tell apart.
_HOST_PATTERNS = (
    re.compile(r"\b[a-z][a-z0-9+.-]*://(?:[^@/\s]+@)?(?P<host>[a-z0-9.-]+)", re.IGNORECASE),
    re.compile(r"(?<![/\w])[\w.+-]+@(?P<host>[a-z0-9-]+(?:\.[a-z0-9-]+)+)", re.IGNORECASE),
    re.compile(
        r"(?<![\w.@/-])(?P<host>(?:[a-z0-9-]+\.){2,}"
        r"(?:com|net|org|io|dev|co|app|cloud|ai|internal|corp|local|lan|intranet))(?![\w.-])",
        re.IGNORECASE,
    ),
)


def host_findings(lines: list[tuple[str, int, str]]) -> list[Finding]:
    """Hosts that are not a public forge, a reserved example domain or this machine."""
    findings: dict[tuple[str, int, str], Finding] = {}
    for where, number, text in lines:
        if ALLOW_MARKER in text:
            continue
        for pattern in _HOST_PATTERNS:
            for match in pattern.finditer(text):
                host = match.group("host").lower().rstrip(".")
                if (
                    _is_public_host(host)
                    or host in ("localhost", "127.0.0.1")
                    or host.rsplit(".", 1)[-1] in RESERVED_TLDS
                    or any(host == d or host.endswith("." + d) for d in ALLOWED_EMAIL_DOMAINS)
                ):
                    continue
                findings.setdefault(
                    (where, number, host),
                    Finding(where, number, host, "a host in a shipped routine template"),
                )
    return list(findings.values())


def messages_for(revision_range: str, cwd: str | None) -> list[tuple[str, int, str]]:
    shown = _read(["log", "--format=%H%x00%B%x01", revision_range], cwd)
    lines: list[tuple[str, int, str]] = []
    for entry in shown.split("\x01"):
        if "\x00" not in entry:
            continue
        sha, body = entry.strip("\n").split("\x00", 1)
        for i, text in enumerate(body.splitlines(), start=1):
            lines.append((f"commit {sha[:9]} message", i, text))
    return lines


def message_lines(text: str, where: str = "commit message") -> list[tuple[str, int, str]]:
    return [
        (where, i, line)
        for i, line in enumerate(text.splitlines(), start=1)
        if not line.startswith("#")
    ]


def text_lines(text: str, where: str) -> list[tuple[str, int, str]]:
    """Every line of ``text``. An issue or pull request body's ``#`` lines are headings."""
    return [(where, i, line) for i, line in enumerate(text.splitlines(), start=1)]


def check(
    *,
    staged: bool = False,
    revision_range: str | None = None,
    message_file: str | None = None,
    text_files: list[str] | None = None,
    cwd: str | None = None,
) -> list[Finding]:
    terms = private_terms(cwd)
    lines: list[tuple[str, int, str]] = []
    if message_file:
        lines += message_lines(Path(message_file).read_text(encoding="utf-8"))
    for path in text_files or []:
        lines += text_lines(Path(path).read_text(encoding="utf-8"), path)
    found: list[Finding] = []
    if staged or revision_range:
        added = added_lines(diff_for(staged=staged, revision_range=revision_range, cwd=cwd))
        lines += added
        paths = changed_paths(staged=staged, revision_range=revision_range, cwd=cwd)
        found += local_state_findings(paths, cwd)
        found += host_findings([line for line in added if _template_parts(line[0]) is not None])
    if revision_range:
        lines += messages_for(revision_range, cwd)
    return found + scan_lines(lines, terms)
