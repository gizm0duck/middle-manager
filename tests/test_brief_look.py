"""Briefs and the house stylesheet stay plain: no stripes, chips, all-caps or metric cards."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from middle_manager.command_center import annotate, demo

SKILLS = Path(__file__).resolve().parents[1] / ".agents" / "skills"
STRIPE = re.compile(r"border-(?:left|right)(?:-width)?:\s*(?:[2-9]|\d\d)px|inset [2-9]px 0 0")


def _read(path: str) -> str:
    return (SKILLS / path).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "path",
    [
        "manager-brief/assets/template.html",
        "review-surfaces/assets/ads.css",
        "review-surfaces/assets/surface.html",
        "status-update/SKILL.md",
    ],
)
def test_nothing_that_makes_a_document_shouts_or_wears_a_stripe(path) -> None:
    text = _read(path)
    assert not STRIPE.search(text)
    assert "text-transform: uppercase" not in text


def test_the_brief_template_is_rows_with_status_words() -> None:
    page = _read("manager-brief/assets/template.html")
    assert not re.search(r'class="(?:tile|tiles|chip|hero|big|tag|box)[ "]', page)
    assert "<script" not in page and "linear-gradient" not in page
    states = re.findall(r'<span class="state( risk| warn)?">([^<]+)</span>', page)
    assert [word for _, word in states] == ["At risk", "Slipping", "Unstaffed", "Done"]
    assert dict((w, c.strip()) for c, w in states)["Done"] == "", "only trouble is colored"
    assert page.count("Details and evidence") == len(states)
    assert page.index("What I need from you") < page.index("Where things stand")


def test_the_brief_skill_teaches_the_same_status_words_and_look() -> None:
    skill = _read("manager-brief/SKILL.md")
    for word in ("At risk", "Watch, Slipping, Paused", "Unstaffed", "Done"):
        assert f"| {word} |" in skill
    assert "## How it looks" in skill and "tile" not in skill
    for other in ("status-update/SKILL.md", "align-with-the-user/SKILL.md"):
        assert "How it looks" in _read(other), other


def test_a_brief_takes_the_installations_colors_and_keeps_its_own_styles(mm_home) -> None:
    (mm_home / "review-surfaces").mkdir(parents=True)
    (mm_home / "review-surfaces" / "style.css").write_text(":root { --ads-surface: #123456; }")
    frame = annotate._frame("<p>x</p>", "body { margin: 0; }")
    assert "--ads-surface: #123456" in frame and "body { margin: 0; }" in frame
    assert frame.index("--ads-surface") < frame.index("body { margin: 0; }")
    assert "ads-lozenge" not in frame, "the house rules stay out of a page with its own"
    assert "var(--ads-surface," in demo.BRIEF_TEMPLATE.read_text(encoding="utf-8")


def test_the_weekly_brief_page_wears_the_same_look() -> None:
    """The weekly brief routine renders from its own template; the house rules hold there too."""
    from middle_manager.command_center import routine_templates

    page = routine_templates.templates_root() / "weekly-brief" / "scripts" / "page.html"
    text = page.read_text(encoding="utf-8")
    assert not STRIPE.search(text)
    assert "text-transform: uppercase" not in text
    assert not re.search(r'class="(?:tile|tiles|chip|hero|big|tag|box)[ "]', text)
    assert "<script" not in text and "linear-gradient" not in text
    assert "var(--ads-surface," in text
