"""The manager steps back before it gives a non-trivial answer.

A first answer to a research question is a draft: it can miss sources, rest on an
inference stated as fact, or cite a snapshot that has since changed. The runtime
contract states the check once, and every skill that produces an answer (or briefs
a worker to produce one) links to it rather than restating it, so the rule can't
drift between copies or be dropped from one of them by a later edit.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "docs" / "manager-runtime.md"
ANCHOR = "manager-runtime.md#step-back-before-you-answer"


def _text(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_the_runtime_contract_states_the_step_back_rule() -> None:
    text = _text(RUNTIME)
    assert "## Step back before you answer" in text
    for check in (
        "What might be missing:",
        "What you assumed:",
        "What is out of date:",
        "What a ranking measures:",
    ):
        assert check in text, check
    assert "what the step-back changed or what is still unverified" in text


@pytest.mark.parametrize(
    "skill",
    ["status-update", "review-a-worker", "brief-a-worker", "prod-readonly-investigation"],
)
def test_answer_producing_skills_link_the_rule(skill: str) -> None:
    text = _text(ROOT / ".agents" / "skills" / skill / "SKILL.md")
    assert ANCHOR in text
