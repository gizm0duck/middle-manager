"""The `infographic` skill's scripts: build, check and screenshot a single-file page.

build.py validates the data against the template's schema, inlines the shared
assets and keeps the data from closing its <script> tag; each of the six
templates builds from its example and passes check.py. check.py fails the
external requests it names, a meta refresh, and a page whose
Content-Security-Policy is missing, misplaced or weaker than the one every
template carries: that policy is what keeps a page off the network, however the
page makes a request. shoot.py is tested in its pure parts (the harness, the
Chrome command line, the narrow wrapper), and once against real Chrome when one
is installed.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote

import pytest

SKILL = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "infographic"
SCRIPTS = SKILL / "scripts"
TEMPLATES = ("explorer", "narrative", "matrix", "comparison", "story", "timeseries")


def _load(name: str):
    """Import one of the skill's scripts without leaving its folder on sys.path."""
    saved_path = list(sys.path)
    saved_check = sys.modules.get("check")
    saved_bytecode = sys.dont_write_bytecode
    try:
        spec = importlib.util.spec_from_file_location(f"infographic_{name}", SCRIPTS / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_path
        if saved_check is None:
            sys.modules.pop("check", None)
        else:
            sys.modules["check"] = saved_check
        sys.dont_write_bytecode = saved_bytecode


check = _load("check")
build = _load("build")
shoot = _load("shoot")


def _example(name: str) -> dict:
    return json.loads((SKILL / "examples" / name / "data.json").read_text(encoding="utf-8"))


def _write(tmp_path: Path, data: dict, name: str = "data.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _data_block(page: str):
    parser = check.PageParser()
    parser.feed(page)
    parser.close()
    block = next(s for s in parser.scripts if s["attrs"].get("id") == "ig-data")
    return json.loads(block["text"])


# ---------------------------------------------------------------- build.py


def test_a_missing_required_field_stops_the_build(tmp_path):
    schema = json.loads((SKILL / "templates" / "comparison.schema.json").read_text())
    field = next(k for k in schema["required"] if k != "meta")
    data = _example("comparison")
    del data[field]

    with pytest.raises(build.BuildError, match=rf"data\.{field}: required but missing"):
        build.build("comparison", _write(tmp_path, data), tmp_path / "page.html")
    assert not (tmp_path / "page.html").exists()


def test_a_value_of_the_wrong_type_stops_the_build(tmp_path):
    data = _example("comparison")
    data["meta"]["simulated"] = "yes"

    with pytest.raises(build.BuildError, match=r"data\.meta\.simulated: expected boolean"):
        build.build("comparison", _write(tmp_path, data), tmp_path / "page.html")


def test_the_validator_reports_nested_types_and_required_fields():
    schema = {
        "type": "object",
        "required": ["rows"],
        "properties": {
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["n"],
                    "properties": {"n": {"type": "integer"}},
                },
            }
        },
    }
    validator = build.Validator(schema)

    assert validator.validate({"rows": [{"n": 1}, {"n": 2.0}]}, schema) == []
    assert validator.validate({}, schema) == ["data.rows: required but missing"]
    assert validator.validate({"rows": [{"n": "one"}, {}]}, schema) == [
        "data.rows[0].n: expected integer, got string",
        "data.rows[1].n: required but missing",
    ]


def test_the_build_inlines_the_shared_assets(tmp_path):
    out = tmp_path / "page.html"
    page, _notes, _template = build.build(
        "comparison", SKILL / "examples/comparison/data.json", out
    )

    assert out.read_text(encoding="utf-8") == page
    assert not build.PLACEHOLDER.search(page)
    house = (SKILL / "assets" / "house.css").read_text(encoding="utf-8")
    charts = (SKILL / "assets" / "charts.js").read_text(encoding="utf-8")
    assert house.strip()[:200] in page
    assert charts.strip()[:200] in page
    assert page.count(build.LIB_START) == 2


def test_data_cannot_close_its_script_tag(tmp_path):
    data = _example("comparison")
    data["meta"]["dek"] = "Ends here </script><script>alert(1)</script> and <!-- this"
    page, _notes, _template = build.build(
        "comparison", _write(tmp_path, data), tmp_path / "page.html"
    )

    assert "</script><script>alert(1)" not in page
    assert "<\\/script><script>alert(1)<\\/script>" in page
    assert "<!-- this" not in page
    assert _data_block(page) == data


@pytest.mark.parametrize("name", TEMPLATES)
def test_every_template_builds_from_its_example_and_passes_the_checks(tmp_path, name, capsys):
    out = tmp_path / f"{name}.html"

    code = build.main(
        [
            "--template",
            name,
            "--data",
            str(SKILL / "examples" / name / "data.json"),
            "--out",
            str(out),
        ]
    )

    report = capsys.readouterr().out
    assert code == 0, report
    failures, _warnings, _info = check.run_checks(out.read_text(encoding="utf-8"))
    assert failures == []
    assert "check passed" in report


def test_the_page_skeleton_carries_the_policy():
    shell = (SKILL / "assets" / "shell.html").read_text(encoding="utf-8")
    parser = check.PageParser()
    parser.feed(shell)
    parser.close()

    assert check.csp_failures(parser.metas) == []


# ---------------------------------------------------------------- check.py

PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
{csp}
<title>Test page</title>
{head}
</head><body>
<h1>Riders in the north grew 12% in a year</h1>
{body}
</body></html>
"""
STRICT = f'<meta http-equiv="Content-Security-Policy" content="{check.REQUIRED_CSP}">'


def _page(head: str = "", body: str = "", csp: str = STRICT) -> str:
    return PAGE.format(csp=csp, head=head, body=body)


def _failed(page: str) -> list[dict]:
    failures, _warnings, _info = check.run_checks(page)
    return failures


def test_a_plain_page_with_the_policy_passes():
    assert _failed(_page(body="<p>Plain text.</p><script>var x = 1;</script>")) == []


@pytest.mark.parametrize(
    ("head", "body", "says"),
    [
        ("", '<img src="https://example.com/a.png" alt="">', "<img src> loads https://example.com"),
        ("", '<img srcset="x.png 1x, //example.com/b.png 2x" alt="">', "//example.com/b.png"),
        ('<link rel="stylesheet" href="https://example.com/s.css">', "", "<link href> loads"),
        ('<script src="https://example.com/x.js"></script>', "", "<script src> loads"),
        ('<script src="lib.js"></script>', "", "points at a separate file"),
        ("<style>@import url(https://example.com/s.css);</style>", "", "@import"),
        ("<style>b { background: url(https://example.com/b.png); }</style>", "", "url(https"),
        ('<style>b { background: url("pic.png"); }</style>', "", "inline it as a data: URL"),
        ("", '<p style="background:url(https://example.com/c.png)">x</p>', "url(https"),
        ("", "<script>fetch('https://example.com/d.json')</script>", "fetch(https"),
        ("", "<script>new XMLHttpRequest()</script>", "network call new XMLHttpRequest"),
        ("", "<script>new WebSocket(u)</script>", "network call new WebSocket"),
        ("", "<script>new EventSource(u)</script>", "network call new EventSource"),
        ("", "<script>navigator.sendBeacon(u, d)</script>", "sendBeacon"),
        ("", "<script>import('https://example.com/m.js')</script>", "import from https"),
        ("", '<form action="https://example.com/post"></form>', "<form action> loads"),
        ('<meta http-equiv="refresh" content="0; url=https://example.com/">', "", "refresh"),
    ],
)
def test_a_request_the_check_names_fails_the_page(head, body, says):
    failures = _failed(_page(head=head, body=body))

    assert any(f["check"] == "external" and says in f["message"] for f in failures), failures


@pytest.mark.parametrize(
    "storage", ["localStorage.setItem('a', 1)", "sessionStorage.a = 1", "document.cookie = 'a=1'"]
)
def test_persisting_state_fails_the_page(storage):
    failures = _failed(_page(body=f"<script>{storage}</script>"))

    assert [f["check"] for f in failures] == ["storage"]


def test_a_page_without_the_policy_fails():
    failures = _failed(_page(csp=""))

    assert [f["check"] for f in failures] == ["csp"]
    assert "no Content-Security-Policy" in failures[0]["message"]


def test_the_policy_is_what_stops_requests_no_pattern_can_see():
    # None of these is a pattern check.py looks for, so a page without the policy
    # would make each request; the policy is what stops them, and the page fails
    # only because its policy is missing.
    script = """<script>
      new Image().src = "https://example.com/pixel.png";
      var s = document.createElement("script"); s.src = "https://example.com/x.js";
      new Worker(workerUrl);
      document.body.style.backgroundImage = "url(" + base + "/bg.png)";
    </script>
    <iframe srcdoc="&lt;img src=&quot;https://example.com/i.png&quot;&gt;"></iframe>"""

    assert _failed(_page(body=script)) == []
    assert [f["check"] for f in _failed(_page(body=script, csp=""))] == ["csp"]


@pytest.mark.parametrize(
    ("policy", "says"),
    [
        ("default-src 'self'; base-uri 'none'; form-action 'none'", "default-src must be 'none'"),
        ("script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'", "default-src"),
        (check.REQUIRED_CSP.replace("; base-uri 'none'", ""), "base-uri must be 'none'"),
        (check.REQUIRED_CSP.replace("; form-action 'none'", ""), "form-action must be 'none'"),
        (
            check.REQUIRED_CSP.replace("img-src data:", "img-src data: https:"),
            "img-src allows https:",
        ),
        (check.REQUIRED_CSP.replace("img-src data:", "img-src *"), "img-src allows *"),
        (check.REQUIRED_CSP + "; connect-src https://example.com", "connect-src allows"),
        (check.REQUIRED_CSP + "; frame-src data:", "frame-src allows data:"),
        (check.REQUIRED_CSP + "; worker-src blob:", "worker-src allows blob:"),
        (
            check.REQUIRED_CSP.replace(
                "script-src 'unsafe-inline'", "script-src 'unsafe-inline' 'unsafe-eval'"
            ),
            "script-src allows 'unsafe-eval'",
        ),
        (
            check.REQUIRED_CSP.replace(
                "script-src 'unsafe-inline'", "script-src 'unsafe-inline' https://cdn.example.com"
            ),
            "script-src allows https://cdn.example.com",
        ),
        (check.REQUIRED_CSP + "; report-uri https://example.com/r", "report-uri sends"),
    ],
)
def test_a_policy_weaker_than_the_required_one_fails(policy, says):
    failures = _failed(_page(csp=f'<meta http-equiv="Content-Security-Policy" content="{policy}">'))

    assert [f["check"] for f in failures] == ["csp"]
    assert says in failures[0]["message"]


@pytest.mark.parametrize(
    "policy",
    [
        check.REQUIRED_CSP,
        check.REQUIRED_CSP.upper(),
        check.REQUIRED_CSP.replace("img-src data:", "img-src 'none'"),
        check.REQUIRED_CSP + "; connect-src 'none'; upgrade-insecure-requests",
        "default-src 'none'; base-uri 'none'; form-action 'none'",
    ],
)
def test_a_policy_as_strict_or_stricter_passes(policy):
    assert check.csp_weaknesses(policy) == []


def test_the_policy_must_come_first_in_the_head():
    late = _page(csp="", head=f"<style>b {{ color: red; }}</style>{STRICT}")
    in_body = _page(csp="", body=STRICT)

    assert "comes after other elements" in _failed(late)[0]["message"]
    assert "outside <head>" in _failed(in_body)[0]["message"]


def test_one_strict_policy_is_enough_beside_a_weaker_one():
    loose = '<meta http-equiv="Content-Security-Policy" content="default-src *">'

    assert _failed(_page(csp=loose + "\n" + STRICT)) == []


# ---------------------------------------------------------------- shoot.py


def test_the_harness_config_cannot_close_its_script_tag():
    cfg = {"state": "", "clicks": ['a[title="</script><script>alert(1)//"]'], "dark": False}

    harness = shoot.harness_for(cfg)

    assert "</script><script>alert(1)" not in harness
    assert harness.count("</script>") == shoot.HARNESS.count("</script>")
    line = next(ln for ln in harness.splitlines() if "var C = " in ln)
    assert json.loads(line.split("var C = ", 1)[1].rstrip(";").replace("<\\/", "</")) == cfg


def test_the_harness_holds_the_copy_to_the_required_policy():
    parser = check.PageParser()
    parser.feed("<html><head>" + shoot.harness_for({"clicks": []}) + "</head></html>")
    parser.close()

    assert check.csp_failures(parser.metas) == []
    assert "securitypolicyviolation" in shoot.HARNESS


@pytest.mark.parametrize("screenshot", [None, "/out/shot.png"])
def test_chrome_always_runs_with_the_network_blocked(screenshot):
    args = shoot.chrome_args("chrome", "/p", 3000, "file:///x.html", 420, 900, True, screenshot)

    assert args[0] == "chrome"
    assert args[-1] == "file:///x.html"
    for flag in shoot.NETWORK_BLOCK:
        assert flag in args
    assert "--force-dark-mode" in args
    assert (f"--screenshot={screenshot}" if screenshot else "--dump-dom") in args


def test_the_narrow_wrapper_starts_the_frame_at_the_height_it_is_given():
    wrapper = shoot.narrow_wrapper("../light/page one.html#step-2", 4321)

    assert f"width:{shoot.NARROW}px;height:4321px" in wrapper
    assert 'src="../light/page one.html#step-2"' in wrapper


def test_read_dom_returns_done_height_and_errors():
    dom = (
        '<html data-ig-height="2400" data-ig-done="1"><body>'
        '<pre id="ig-errors" hidden>error: x &lt; y\n\nblocked request</pre></body></html>'
    )

    assert shoot.read_dom(dom) == (True, 2400, ["error: x < y", "blocked request"])
    assert shoot.read_dom("<html></html>") == (False, None, [])


def test_the_narrow_screenshot_starts_its_frame_at_the_measured_height(tmp_path, monkeypatch):
    # A frame grown after load is captured before the page redraws for its new
    # height, which left the story chart letterboxed at 420 px. The screenshot
    # pass now starts the frame at the height the first pass measured.
    frames = {}

    class FakeChrome:
        def __init__(self, binary, workdir, budget_ms):
            pass

        def run(self, url, width, height, dark, screenshot=None):
            if url.startswith("file://") and "narrow.html" in url:
                path = Path(unquote(url[len("file://") :]))
                frames.setdefault("dump" if screenshot is None else "shot", path.read_text())
            if screenshot is None:
                return (
                    '<html data-ig-height="5000" data-ig-done="1"><pre id="ig-errors"></pre></html>'
                )
            Path(screenshot).write_bytes(b"png")
            return None

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(shoot, "find_chrome", lambda explicit: "chrome")
    monkeypatch.setattr(shoot, "Chrome", FakeChrome)
    monkeypatch.setattr(shoot, "cut_bands", lambda png, name, out_dir: [])
    page = tmp_path / "page.html"
    page.write_text(_page(), encoding="utf-8")

    assert shoot.main([str(page), "--out", str(tmp_path / "shots")]) == 0
    assert "height:900px" in frames["dump"]
    assert "height:5000px" in frames["shot"]


@pytest.mark.integration
def test_a_blocked_request_is_a_page_error_in_real_chrome(tmp_path, monkeypatch, capsys):
    chrome = shoot.find_chrome(None)
    if not chrome:
        pytest.skip("Chrome or Chromium is not installed")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    page = tmp_path / "leak.html"
    page.write_text(
        _page(
            csp="",
            body='<script>new Image().src = "https://example.com/pixel.png";</script>',
        ),
        encoding="utf-8",
    )

    code = shoot.main([str(page), "--out", str(tmp_path / "shots"), "--wait", "200"])

    errors = (tmp_path / "shots" / "errors.txt").read_text(encoding="utf-8")
    assert code == 1, capsys.readouterr()
    assert (
        "blocked request (Content-Security-Policy img-src): https://example.com/pixel.png" in errors
    )
    assert (tmp_path / "shots" / "narrow.png").is_file()


# The sequential ramp shades heat-grid tiles behind printed values. On 2026-12-17 the
# palest step was the sheet's own color, so the worst value in a column read as an
# empty cell rather than a drawn tile. Step 0 now clears the --tiles floor in every mode.


def _block_tokens(css: str, start: str) -> dict[str, str]:
    """The --ig-* hex tokens of the first rule that opens with ``start``."""
    import re

    body = css[css.index(start) :]
    body = body[: body.index("}")]
    return dict(re.findall(r"(--ig-[a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", body))


def _palette_check(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", str(SCRIPTS / "validate_palette.js"), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize(
    "mode, start", [("light", ":root {"), ("dark", 'html[data-theme="dark"] {')]
)
def test_the_shipped_sequential_ramp_reads_as_tiles_down_to_its_palest_step(mode, start):
    tokens = _block_tokens((SKILL / "assets" / "house.css").read_text(), start)
    sheet = (
        tokens.get("--ig-sheet")
        or _block_tokens((SKILL / "assets" / "house.css").read_text(), ":root {")["--ig-sheet"]
    )
    ramp = ",".join(tokens[f"--ig-seq-{i}"] for i in range(7))
    result = _palette_check(ramp, "--tiles", "--mode", mode, "--surface", sheet)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "(tiles)" in result.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_palest_step_equal_to_the_sheet_fails_the_tiles_check_and_marks_keep_2_to_1():
    old = "#f6fcf8,#c4e3cd,#94c9a6,#66af81,#449163,#2e724a,#175533"
    tiles = _palette_check(old, "--tiles", "--mode", "light", "--surface", "#fbfbf9")
    assert tiles.returncode == 1
    assert "below 1.2:1 floor" in tiles.stdout
    marks = _palette_check(
        "#d3ebda,#addbbb,#94c9a6", "--ordinal", "--mode", "light", "--surface", "#fbfbf9"
    )
    assert marks.returncode == 1
    assert "below 2:1 floor" in marks.stdout
