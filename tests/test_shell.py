"""The page's sidebars: what a page renders, and how a side's width is worked out."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from middle_manager.command_center import shell

NODE = shutil.which("node")


def _core(expression: str):
    script = shell.CORE_JS + f"\nconsole.log(JSON.stringify({expression}));"
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_a_page_with_no_sidebars_is_only_the_page():
    html = shell.shell_html("<p>hi</p>", left=None, right=None)
    assert "<aside" not in html and "<p>hi</p>" in html and 'class="ads-page"' in html


def test_each_sidebar_is_named_and_keeps_its_place_around_the_page():
    html = shell.shell_html(
        "<p>hi</p>",
        left=shell.Side("The list", "<b>l</b>"),
        right=shell.Side("The <details>", "<b>r</b>", overlay=True),
    )
    assert html.index('data-side="left"') < html.index("<main") < html.index('data-side="right"')
    assert 'aria-label="The list"' in html and "The &lt;details&gt;" in html
    assert html.count("data-overlay") == 1 and 'data-size="right"' in html
    slim = shell.shell_html("", left=None, right=shell.Side("Sections", "", slim=True))
    assert 'data-side="right" data-size="slim"' in slim
    assert 'class="cc-shell cc-shell--left cc-shell--right"' in html


def test_the_list_marks_the_page_being_read_and_escapes_what_it_shows():
    html = shell.rail(
        "Waiting",
        [("/a", "<b>One</b>", "2 min ago", True), ("/b", "Two", "", False)],
        note="That's all.",
    )
    assert html.count("aria-current=page") == 1 and "<b>One</b>" not in html
    assert "&lt;b&gt;One&lt;/b&gt;" in html and "2 min ago" in html
    assert html.count("<span>") == 1, "a row with nothing to add has no empty line"
    assert "That&#x27;s all." in html


@pytest.mark.skipif(NODE is None, reason="node runs the width rules")
def test_a_saved_width_is_kept_within_the_limits_and_off_most_of_the_screen():
    assert _core("mmSideCore.width('right', null, 1440)") == shell.WIDTHS["right"][0]
    assert _core("mmSideCore.width('right', 5000, 1440)") == shell.WIDTHS["right"][2]
    assert _core("mmSideCore.width('right', 10, 1440)") == shell.WIDTHS["right"][1]
    assert _core("mmSideCore.width('left', 500, 1000)") == 360, "at most 36% of the screen"
    assert _core("mmSideCore.width('right', 'junk', 1440)") == shell.WIDTHS["right"][0]
    assert _core("mmSideCore.width('slim', null, 1440)") == shell.WIDTHS["slim"][0]


@pytest.mark.skipif(NODE is None, reason="node runs the width rules")
def test_dragging_outward_widens_either_side():
    assert _core("mmSideCore.moved('left', 300, 40)") == 340
    assert _core("mmSideCore.moved('right', 300, -40)") == 340


def test_the_grip_and_the_button_say_what_they_do():
    js = shell.SHELL_SCRIPT
    assert "'role', 'separator'" in js and "'aria-expanded'" in js
    assert "Resize the " in js and "Collapse the " in js and "Open the " in js
    for key in ("ArrowLeft", "ArrowRight", "'Home'", "'End'", "dblclick"):
        assert key in js
