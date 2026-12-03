"""One-time sign-in links: how the user's browser gets the Command Center's cookie.

A page used to hand the session cookie and token to whatever asked for it, so any
program on the machine could load ``/`` and answer a card as the user. Now only
``/login`` sets the cookie, and only for a code ``mm app`` just issued. A code works
once and expires after :data:`LIFETIME_SECONDS`. Only its hash is stored, as an
owner-only file under ``<MM_HOME>/command-center/logins/``; deleting that file is
what spends it, so two requests can't both use one code.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import time
from pathlib import Path

from middle_manager.paths import mm_home

LIFETIME_SECONDS = 120
PATH = "/login"
_CODE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")


def _folder() -> Path:
    return mm_home() / "command-center" / "logins"


def _file(code: str) -> Path:
    return _folder() / hashlib.sha256(code.encode("ascii")).hexdigest()


def issue() -> str:
    """A new one-time code. Codes that expired unused are cleared on the way."""
    folder = _folder()
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    for old in folder.iterdir():
        try:
            if time.time() - old.stat().st_mtime > LIFETIME_SECONDS:
                old.unlink()
        except OSError:
            continue
    code = secrets.token_urlsafe(32)
    os.close(os.open(_file(code), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    return code


def spend(code: str) -> bool:
    """Use ``code`` up. True only the first time, and only before it expires."""
    if not _CODE.match(code):
        return False
    path = _file(code)
    try:
        age = time.time() - path.stat().st_mtime
        path.unlink()
    except OSError:
        return False
    return 0 <= age <= LIFETIME_SECONDS


def link(base_url: str) -> str:
    """A one-time sign-in link for the server at ``base_url``."""
    return f"{base_url.rstrip('/')}{PATH}?code={issue()}"
