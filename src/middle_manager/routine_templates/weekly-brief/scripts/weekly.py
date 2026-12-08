"""What the weekly brief's steps share: the reasons, the week, the recipe and the files.

Each step runs as its own process in the routine folder (``python scripts/<step>.py``),
so this module is imported from beside it. It holds no judgment: that is the
``weekly-brief`` skill's.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

#: Why an item is in the brief: exactly one of these, never anything else.
REASONS = (
    "deadline",
    "asked of you",
    "blocks others",
    "at risk",
    "you said it matters",
    "recurring",
)
#: The seven sections, in the order the page shows them.
CATEGORIES = ("decide", "due", "asks", "review", "risk", "meet", "know")
#: A source link: a page the reader can open (see :func:`is_link`).
LINK = re.compile(r"https?://[^\s<>\"'\x00-\x1f\x7f]+")
#: One label of a host name: letters, digits and hyphens, not at either end.
_HOST_LABEL = re.compile(r"(?!-)[\w-]{1,63}(?<!-)")
#: How much collected text the scripts carry forward, per field.
CAPS = {"title": 160, "short": 60, "body": 400, "label": 120, "read": 200, "line": 400}
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri")
LONG_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
CLOCK = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
#: The doc key of a week's brief: one document per week, revised if run again.
KEY_PREFIX = "weekly-brief-"


def env_path(name: str) -> Path:
    return Path(os.environ[name])


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- the week


def zone() -> str:
    """The user's timezone: this machine's, as the routine's schedule reads it."""
    try:
        from middle_manager.command_center.routines import local_zone

        return local_zone()
    except ImportError:  # pragma: no cover - the runner always sets PYTHONPATH
        return "UTC"


#: The weekdays the brief's schedule opens on (its routine.json), Monday first.
WORKDAYS = ["mon", "tue", "wed", "thu", "fri"]


def monday_of(given: str, today: date, period: str = "") -> date:
    """The Monday a brief is for: ``given`` (any day of that week), else the run's week.

    The run's week is ``period`` (``MM_PERIOD``, what the schedule counts the run
    as building); without one, the same rule computed here from ``today``: on a
    Saturday or Sunday the brief is for the week ahead (``routines.week_start``,
    the one definition both use).
    """
    if given.strip():
        day = date.fromisoformat(given.strip())
        return day - timedelta(days=day.weekday())
    if period.strip():
        day = date.fromisoformat(period.strip())
        return day - timedelta(days=day.weekday())
    from middle_manager.command_center.routines import week_start

    return week_start(WORKDAYS, today)


def long_date(day: date) -> str:
    return f"{LONG_DAYS[day.weekday()]} {day.day} {MONTHS[day.month - 1]}"


def week(monday: date, tz: str) -> dict[str, Any]:
    days = []
    for n in range(5):
        day = monday + timedelta(days=n)
        days.append(
            {
                "date": day.isoformat(),
                "name": DAY_NAMES[n],
                "label": f"{DAY_NAMES[n]} {day.day}",
                "long": long_date(day),
                "month": MONTHS[day.month - 1][:3],
            }
        )
    start = datetime.combine(monday, datetime.min.time(), tzinfo=ZoneInfo(tz))
    return {
        "monday": monday.isoformat(),
        "friday": (monday + timedelta(days=4)).isoformat(),
        "days": days,
        "tz": tz,
        "starts": start.astimezone(UTC).isoformat(timespec="seconds"),
        "ends": (start + timedelta(days=5)).astimezone(UTC).isoformat(timespec="seconds"),
    }


def doc_key(monday: str) -> str:
    return f"{KEY_PREFIX}{monday}"


# --------------------------------------------------------------------------- the recipe


def base_recipe() -> Path:
    return Path(__file__).resolve().parent / "recipe.json"


def recipe(state_dir: Path) -> tuple[dict[str, Any], Path]:
    """The user's recipe: ``state/recipe.json``, copied from the base the first time."""
    mine = state_dir / "recipe.json"
    if not mine.is_file():
        state_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(base_recipe(), mine)
    return read_json(mine), mine


# --------------------------------------------------------------------------- items


def visible(text: Any) -> bool:
    """Does ``text`` show something: a letter or a digit, once format and control characters go?

    ``str.strip()`` keeps zero-width spaces, word joiners and byte-order marks, so a
    label made only of them would pass as text and show nothing.
    """
    if not isinstance(text, str):
        return False
    return any(unicodedata.category(ch)[0] in "LN" for ch in text)


def is_link(url: Any) -> bool:
    """A page the reader can open: http(s), a real host, no space or control character."""
    if not isinstance(url, str) or not LINK.fullmatch(url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        parts.port  # noqa: B018 - raises ValueError for a port that is not a number
    except ValueError:
        return False
    if host.startswith("[") or ":" in host:
        return bool(host.strip("[]"))  # an IPv6 address
    labels = host.rstrip(".").split(".")
    return bool(host.rstrip(".")) and all(_HOST_LABEL.fullmatch(label) for label in labels)


def cap(text: Any, field: str) -> str:
    """Collected text as the scripts carry it: one line, at most ``CAPS[field]`` characters."""
    flat = " ".join(str(text or "").split())
    limit = CAPS[field]
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def problems_with(item: dict[str, Any]) -> list[str]:
    """What keeps an item out of the brief: no source link, or not exactly one listed reason."""
    out = []
    source = item.get("source")
    url = source.get("url") if isinstance(source, dict) else None
    if not is_link(url):
        out.append("it has no source link")
    if not isinstance(source, dict) or not visible(source.get("label")):
        out.append("its source has no label")
    reason = item.get("reason")
    if not isinstance(reason, str) or reason not in REASONS:
        out.append(f"its reason {reason!r} is not one of: {', '.join(REASONS)}")
    if item.get("category") not in CATEGORIES:
        out.append(f"its category {item.get('category')!r} is not one of {', '.join(CATEGORIES)}")
    if not visible(item.get("title")):
        out.append("it has no title")
    return out


def same_key(item: dict[str, Any]) -> str:
    """What makes two candidates the same thing: their ``same_as``, else their source link."""
    given = str(item.get("same_as") or "").strip().lower()
    if given:
        return given
    url = str((item.get("source") or {}).get("url") or "").strip().lower()
    return url.rstrip("/")


def minutes(clock: str) -> int:
    hours, mins = clock.split(":")
    return int(hours) * 60 + int(mins)
