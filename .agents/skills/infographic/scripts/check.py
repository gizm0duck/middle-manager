#!/usr/bin/env python3
"""Static checks for a single-file infographic page.

Usage:
    python3 check.py page.html [--json]

Exit code 0 when there are no failures (warnings alone do not fail), 1 when any
check fails, 2 when the file cannot be read.

Conventions this script relies on
---------------------------------
Library code. The shared stylesheet and chart library are inlined by build.py.
Wrap them in tags marked as library code so their comments and identifiers are
not scanned for banned phrases or code-like labels:

    <style data-ig="lib">/*@house*/</style>
    <script data-ig="lib">/*@charts*/</script>

build.py also surrounds the inlined text with the comments /*ig-lib:start*/ and
/*ig-lib:end*/, and anything between those markers is skipped the same way, so
a template that forgets the attribute is still handled. Library code is still
scanned for em dashes, external resources and storage APIs.

Data. The page data lives in
    <script id="ig-data" type="application/json">...</script>
Its `meta` block (title, dek, simulated) and any `labels` maps (id to plain
name, at any depth) are checked.

data-ig attributes read by this script:
    data-ig="lib"             library style or script, skipped for wording checks
    data-ig="chart"           a chart; each needs a table view
    data-ig="table-view"      a table view of a chart's numbers
    data-ig="simulated-note"  element that the template fills with the dummy-data
                              note at runtime; its presence satisfies that check

No network. Every page carries, in <head> before any other element but <meta>
and <title>, the Content-Security-Policy in REQUIRED_CSP: nothing loads from
anywhere, inline scripts and styles run, and images and fonts come only from
data: URLs. That policy, not the patterns below, is what keeps a page off the
network: the browser refuses `new Image().src = "https://..."`, a script made
with a remote src, a Worker, a CSS url() set from JavaScript and a remote image
inside an <iframe srcdoc> alike. check.py fails a page whose policy is missing,
misplaced or weaker than that one, and a <meta http-equiv="refresh">, which the
policy cannot stop. The patterns below only name what a page tried to load.

Fails on: em dashes, banned phrases, a missing or weaker Content-Security-Policy,
a meta refresh, external resources, storage APIs, local file references that
break the single-file rule, and a missing dummy-data note when meta.simulated
is true.
Warns on: code-like label text, long or semicolon headlines, charts without a
table view, web links that lack target="_blank" rel="noopener".
"""

import argparse
import json
import re
import sys
from html.parser import HTMLParser

LIB_START = "/*ig-lib:start*/"
LIB_END = "/*ig-lib:end*/"

BANNED = [
    ("load" + "-bearing", re.compile(r"\bload[\s-]bearing\b", re.I)),
    ("leverage", re.compile(r"\bleverag(?:e|es|ed|ing)\b", re.I)),
    ("robust", re.compile(r"\brobust(?:ly|ness)?\b", re.I)),
    ("deep dive", re.compile(r"\bdeep[\s-]div(?:e|es|ing)\b", re.I)),
    ("key insights", re.compile(r"\bkey\s+insights?\b", re.I)),
    ("it's worth noting", re.compile(r"\b(?:it['’]?s|it\s+is)\s+worth\s+noting\b", re.I)),
    ("interestingly", re.compile(r"\binterestingly\b", re.I)),
]

#: The policy every page carries, as a <meta http-equiv="Content-Security-Policy">.
#: Nothing loads from the network; inline scripts and styles run; images and
#: fonts only from data: URLs; no <base> and no form submission.
REQUIRED_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; base-uri 'none'; form-action 'none'"
)
#: The most each directive may allow. A directive not named here may allow nothing.
CSP_ALLOWED = {
    "script-src": {"'unsafe-inline'"},
    "script-src-elem": {"'unsafe-inline'"},
    "script-src-attr": {"'unsafe-inline'"},
    "style-src": {"'unsafe-inline'"},
    "style-src-elem": {"'unsafe-inline'"},
    "style-src-attr": {"'unsafe-inline'"},
    "img-src": {"data:"},
    "font-src": {"data:"},
}
#: Directives the policy must state, because nothing falls back to default-src for them.
CSP_REQUIRED = ("default-src", "base-uri", "form-action")
#: Directives that load nothing and restrict, so any value is fine.
CSP_HARMLESS = {
    "upgrade-insecure-requests",
    "block-all-mixed-content",
    "sandbox",
    "require-trusted-types-for",
    "trusted-types",
}
#: Elements that may come before the policy in <head>.
BEFORE_CSP_OK = {"html", "head", "meta", "title"}

STORAGE = re.compile(r"\b(localStorage|sessionStorage|indexedDB)\b|\bdocument\s*\.\s*cookie\b")
EXTERNAL_URL = re.compile(r"^\s*(?:https?:)?//", re.I)
CSS_URL = re.compile(r"url\(\s*(['\"]?)([^)'\"]*)\1\s*\)", re.I)
CSS_IMPORT = re.compile(r"@import\s+(?:url\(\s*)?['\"]?([^'\")\s;]+)", re.I)
JS_FETCH = re.compile(r"\bfetch\s*\(\s*(['\"`])((?:https?:)?//[^'\"`]*)\1", re.I)
JS_FETCH_ANY = re.compile(r"\bfetch\s*\(")
JS_NETWORK = re.compile(
    r"\bnew\s+(XMLHttpRequest|WebSocket|EventSource)\b|\bnavigator\s*\.\s*sendBeacon\b"
)
JS_IMPORT = re.compile(r"\bimport\s*(?:\(\s*|[^'\"`;]*?from\s*)(['\"`])((?:https?:)?//[^'\"`]*)\1")

# Code-like label text.
CODE_CAPS = re.compile(r"\b(?=[A-Z0-9_]*[A-Z])(?=[A-Z0-9_]*\d)[A-Z][A-Z0-9_]+\b")
CODE_SNAKE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b")
CODE_ID = re.compile(r"\b[A-Za-z]+-\d+\b")
KEBAB_WHOLE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
CAPS_OK = re.compile(r"^(?:Q[1-4]|H[12]|FY\d{2}(?:\d{2})?|CO2|MP3|MP4|PM2|PM10|P\d{2})$")

# Resource attributes: any of these pointing at the network fails.
RESOURCE_ATTRS = {
    "src",
    "srcset",
    "poster",
    "data",
    "action",
    "xlink:href",
    "background",
    "formaction",
}
VISIBLE_ATTRS = {"title", "alt", "aria-label", "placeholder", "aria-description"}
SKIP_TEXT_TAGS = {"script", "style", "template", "noscript", "title"}


def line_of(text, index):
    return text.count("\n", 0, index) + 1


def snippet(text, start, end, pad=30):
    s = text[max(0, start - pad) : min(len(text), end + pad)]
    return " ".join(s.split())


def strip_lib_regions(text):
    """Blank out text between ig-lib markers, keeping newlines so line numbers hold."""
    out = []
    pos = 0
    while True:
        a = text.find(LIB_START, pos)
        if a < 0:
            out.append(text[pos:])
            break
        b = text.find(LIB_END, a)
        if b < 0:
            b = len(text)
        out.append(text[pos:a])
        out.append(re.sub(r"[^\n]", " ", text[a : b + len(LIB_END)]))
        pos = b + len(LIB_END)
    return "".join(out)


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.texts = []  # (line, text) visible text nodes
        self.attr_texts = []  # (line, attr, text) visible attribute values
        self.scripts = []  # dict(line, text, lib, attrs)
        self.styles = []  # dict(line, text, lib)
        self.style_attrs = []  # (line, css)
        self.handler_attrs = []  # (line, js) from on* attributes
        self.resources = []  # (line, tag, attr, value)
        self.links = []  # (line, href, target, rel)
        self.ig_counts = {}
        self.h1 = []
        self.metas = []  # dict(line, http_equiv, content, in_head, first)
        self._active_seen = False
        self._raw = None

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, closed=False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, closed=True)

    def _start(self, tag, attrs, closed):
        line = self.getpos()[0]
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if tag == "meta":
            self.metas.append(
                {
                    "line": line,
                    "http_equiv": a.get("http-equiv", "").strip().lower(),
                    "content": a.get("content", ""),
                    "in_head": "head" in self.stack,
                    "first": not self._active_seen,
                }
            )
        elif tag not in BEFORE_CSP_OK:
            self._active_seen = True
        ig = a.get("data-ig")
        if ig:
            for token in ig.split():
                self.ig_counts[token] = self.ig_counts.get(token, 0) + 1
        for k, v in a.items():
            if k in VISIBLE_ATTRS and v.strip():
                self.attr_texts.append((line, k, v))
            if k == "style":
                self.style_attrs.append((line, v))
            if k.startswith("on"):
                self.handler_attrs.append((line, v))
            if k in RESOURCE_ATTRS:
                self.resources.append((line, tag, k, v))
            if k == "href":
                if tag == "a" or (tag == "area"):
                    self.links.append((line, v, a.get("target", ""), a.get("rel", "")))
                else:
                    self.resources.append((line, tag, k, v))
        if tag in ("script", "style") and not closed:
            self._raw = {"tag": tag, "line": line, "attrs": a, "parts": []}
        if not closed and tag not in VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if self._raw is not None and tag == self._raw["tag"]:
            r = self._raw
            entry = {
                "line": r["line"],
                "text": "".join(r["parts"]),
                "attrs": r["attrs"],
                "lib": "lib" in r["attrs"].get("data-ig", "").split(),
            }
            (self.scripts if tag == "script" else self.styles).append(entry)
            self._raw = None
        if tag in self.stack:
            while self.stack:
                if self.stack.pop() == tag:
                    break

    def handle_data(self, data):
        if self._raw is not None:
            self._raw["parts"].append(data)
            return
        if any(t in SKIP_TEXT_TAGS for t in self.stack):
            return
        if data.strip():
            line = self.getpos()[0]
            self.texts.append((line, data))
            if "h1" in self.stack:
                self.h1.append(data)


VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


def is_external(url):
    return bool(EXTERNAL_URL.match(url or ""))


def is_local_file_ref(url):
    u = (url or "").strip()
    if not u or u.startswith(("#", "data:", "blob:", "about:", "javascript:", "mailto:")):
        return False
    return not is_external(u)


def walk_labels(node, path="data"):
    """Yield (path, key, value) for every string in any `labels` map."""
    if isinstance(node, dict):
        for k, v in node.items():
            p = f"{path}.{k}"
            if k == "labels" and isinstance(v, dict):
                for lk, lv in v.items():
                    if isinstance(lv, str):
                        yield (f"{p}.{lk}", lk, lv)
                    elif isinstance(lv, dict):
                        for sub in walk_labels({"labels": lv}, p + "." + lk):
                            yield sub
            else:
                for sub in walk_labels(v, p):
                    yield sub
    elif isinstance(node, list):
        for i, v in enumerate(node):
            for sub in walk_labels(v, f"{path}[{i}]"):
                yield sub


def walk_strings(node, path="data"):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            for sub in walk_strings(v, f"{path}.{k}"):
                yield sub
    elif isinstance(node, list):
        for i, v in enumerate(node):
            for sub in walk_strings(v, f"{path}[{i}]"):
                yield sub


def code_like(text, whole_label=False):
    hits = []
    for m in CODE_CAPS.finditer(text):
        if not CAPS_OK.match(m.group(0)):
            hits.append(m.group(0))
    hits += [m.group(0) for m in CODE_SNAKE.finditer(text)]
    hits += [m.group(0) for m in CODE_ID.finditer(text)]
    if whole_label and KEBAB_WHOLE.match(text.strip()):
        hits.append(text.strip())
    seen = []
    for h in hits:
        if h not in seen:
            seen.append(h)
    return seen


def parse_csp(policy):
    """Return {directive: [sources]} for a policy, keeping the first of a repeated directive."""
    out = {}
    for part in policy.split(";"):
        tokens = part.split()
        if not tokens:
            continue
        name = tokens[0].lower()
        if name not in out:
            out[name] = [s.lower() for s in tokens[1:]]
    return out


def csp_weaknesses(policy):
    """Return the ways a policy allows more than REQUIRED_CSP (empty when it is as strict)."""
    directives = parse_csp(policy)
    problems = []
    for name in CSP_REQUIRED:
        if directives.get(name) != ["'none'"]:
            got = " ".join(directives[name]) if name in directives else "missing"
            problems.append(f"{name} must be 'none' (got {got})")
    for name, sources in directives.items():
        if name in CSP_REQUIRED or name in CSP_HARMLESS:
            continue
        if name in ("report-uri", "report-to"):
            problems.append(f"{name} sends violation reports over the network")
            continue
        allowed = CSP_ALLOWED.get(name, set()) | {"'none'"}
        extra = [s for s in sources if s not in allowed]
        if extra:
            most = " ".join(sorted(allowed - {"'none'"})) or "'none'"
            problems.append(f"{name} allows {' '.join(extra)} (at most {most})")
    return problems


def csp_failures(metas):
    """Return failure messages for the page's Content-Security-Policy meta tags."""
    policies = [m for m in metas if m["http_equiv"] == "content-security-policy"]
    if not policies:
        return [
            (
                None,
                "no Content-Security-Policy meta tag; add "
                f'<meta http-equiv="Content-Security-Policy" content="{REQUIRED_CSP}"> '
                "right after <meta charset>",
            )
        ]
    # Every policy is enforced, so one strict, well-placed policy is enough.
    found = []
    for m in policies:
        if not m["in_head"]:
            found.append((m["line"], "the Content-Security-Policy meta tag is outside <head>"))
            continue
        if not m["first"]:
            found.append(
                (
                    m["line"],
                    "the Content-Security-Policy meta tag comes after other elements; "
                    "put it right after <meta charset> so it covers everything",
                )
            )
            continue
        weak = csp_weaknesses(m["content"])
        if not weak:
            return []
        found.append(
            (
                m["line"],
                "the Content-Security-Policy is weaker than required: "
                + "; ".join(weak)
                + f'. Use "{REQUIRED_CSP}"',
            )
        )
    return found


def run_checks(html):
    """Return (failures, warnings, info); each a list of dicts with check, line, message."""
    failures, warnings, info = [], [], []

    def fail(check, msg, line=None):
        failures.append({"check": check, "line": line, "message": msg})

    def warn(check, msg, line=None):
        warnings.append({"check": check, "line": line, "message": msg})

    # Em dashes anywhere in the file, as a character or an entity.
    for m in re.finditer("\u2014|&mdash;|&#8212;|&#x2014;|\\\\u2014", html, re.I):
        fail("em-dash", f'em dash: "{snippet(html, m.start(), m.end())}"', line_of(html, m.start()))

    parser = PageParser()
    parser.feed(html)
    parser.close()

    # Data block.
    data = None
    for s in parser.scripts:
        if s["attrs"].get("id") == "ig-data":
            raw = s["text"].strip()
            if raw == "/*@data*/":
                fail("data", "the ig-data block still holds the /*@data*/ placeholder", s["line"])
                break
            try:
                data = json.loads(raw)
            except ValueError as e:
                fail("data", f"ig-data is not valid JSON: {e}", s["line"])
            break
    if data is None and not any(f["check"] == "data" for f in failures):
        info.append(
            {
                "check": "data",
                "line": None,
                "message": 'no <script id="ig-data"> block found; data checks skipped',
            }
        )
    meta = data.get("meta") if isinstance(data, dict) else None
    meta = meta if isinstance(meta, dict) else {}

    # Text to scan for wording: visible text, visible attributes, page scripts and data strings.
    wording = [(ln, "text", t) for ln, t in parser.texts]
    wording += [(ln, f"{attr} attribute", t) for ln, attr, t in parser.attr_texts]
    page_scripts = [s for s in parser.scripts if not s["lib"] and s["attrs"].get("id") != "ig-data"]
    for s in page_scripts:
        wording.append((s["line"], "script", strip_lib_regions(s["text"])))
    for s in parser.styles:
        if not s["lib"]:
            wording.append((s["line"], "style", strip_lib_regions(s["text"])))
    if data is not None:
        for path, val in walk_strings(data):
            wording.append((None, path, val))

    for ln, where, text in wording:
        for name, rx in BANNED:
            for m in rx.finditer(text):
                line = ln + text.count("\n", 0, m.start()) if ln else None
                fail(
                    "banned-phrase",
                    f'"{name}" in {where}: "{snippet(text, m.start(), m.end())}"',
                    line,
                )

    # No network: the policy, then a meta refresh, which the policy cannot stop.
    for ln, msg in csp_failures(parser.metas):
        fail("csp", msg, ln)
    for m in parser.metas:
        if m["http_equiv"] == "refresh":
            fail(
                "external",
                f'<meta http-equiv="refresh" content="{m["content"]}"> reloads or leaves the page',
                m["line"],
            )

    # External resources and storage: all scripts and styles, library included.
    for ln, tag, attr, val in parser.resources:
        for part in val.split(",") if attr == "srcset" else [val]:
            url = part.strip().split(" ")[0] if attr == "srcset" else part
            if is_external(url):
                fail("external", f"<{tag} {attr}> loads {url.strip()}", ln)
            elif attr in (
                "src",
                "srcset",
                "href",
                "data",
                "poster",
                "xlink:href",
            ) and is_local_file_ref(url):
                fail(
                    "external",
                    f"<{tag} {attr}> points at a separate file ({url.strip()}); inline it",
                    ln,
                )

    css_blocks = [(s["line"], s["text"]) for s in parser.styles] + parser.style_attrs
    for ln, css in css_blocks:
        for m in CSS_IMPORT.finditer(css):
            fail("external", f"@import {m.group(1)}", ln + css.count("\n", 0, m.start()))
        for m in CSS_URL.finditer(css):
            if re.search(r"@import\s*$", css[max(0, m.start() - 12) : m.start()], re.I):
                continue
            u = m.group(2).strip()
            if is_external(u):
                fail("external", f"url({u})", ln + css.count("\n", 0, m.start()))
            elif is_local_file_ref(u):
                fail(
                    "external",
                    f"url({u}) points at a separate file; inline it as a data: URL",
                    ln + css.count("\n", 0, m.start()),
                )

    js_blocks = [
        (s["line"], s["text"]) for s in parser.scripts if s["attrs"].get("id") != "ig-data"
    ]
    js_blocks += parser.handler_attrs
    for ln, js in js_blocks:
        for m in JS_FETCH.finditer(js):
            fail("external", f"fetch({m.group(2)})", ln + js.count("\n", 0, m.start()))
        for m in JS_IMPORT.finditer(js):
            fail("external", f"import from {m.group(2)}", ln + js.count("\n", 0, m.start()))
        for m in JS_NETWORK.finditer(js):
            fail("external", f"network call {m.group(0)}", ln + js.count("\n", 0, m.start()))
        for m in JS_FETCH_ANY.finditer(js):
            if not JS_FETCH.match(js, m.start()):
                warn(
                    "external",
                    f'fetch() call: "{snippet(js, m.start(), m.end())}"; pages must not load data',
                    ln + js.count("\n", 0, m.start()),
                )
        for m in STORAGE.finditer(js):
            fail(
                "storage",
                f"{m.group(0)} used; pages must not persist state",
                ln + js.count("\n", 0, m.start()),
            )

    for ln, href, target, rel in parser.links:
        if is_external(href):
            rels = rel.lower().split()
            if target != "_blank" or "noopener" not in rels:
                warn("link", f'web link {href} should have target="_blank" rel="noopener"', ln)

    # Dummy-data note.
    if meta.get("simulated") is True:
        visible = (
            " ".join(t for _, t in parser.texts)
            + " "
            + " ".join(t for _, _, t in parser.attr_texts)
        )
        if "dummy data" not in visible.lower() and not parser.ig_counts.get("simulated-note"):
            fail(
                "simulated-note",
                'meta.simulated is true but the page has no "Dummy data" note '
                'and no data-ig="simulated-note" element',
            )

    # Code-like labels.
    for ln, t in parser.texts:
        for code in code_like(t):
            warn(
                "code-label",
                f'text looks like a code: "{code}" in "{" ".join(t.split())[:80]}"',
                ln,
            )
    if data is not None:
        for path, key, val in walk_labels(data):
            codes = code_like(val, whole_label=True)
            if codes:
                warn("code-label", f'{path} = "{val}" looks like a code; use a plain name')
            elif val.strip() == key and (CODE_SNAKE.search(key) or KEBAB_WHOLE.match(key)):
                warn("code-label", f'{path} repeats its id "{key}"; use a plain name')

    # Headline.
    title = meta.get("title") if isinstance(meta.get("title"), str) else None
    if title is None and parser.h1:
        title = " ".join(" ".join(parser.h1).split())
    if title:
        words = len(title.split())
        if words > 20:
            warn("headline", f'headline has {words} words (aim for 20 or fewer): "{title}"')
        if ";" in title:
            warn("headline", f'headline contains a semicolon: "{title}"')

    # Charts and table views.
    charts = parser.ig_counts.get("chart", 0)
    tables = parser.ig_counts.get("table-view", 0)
    if charts > tables:
        warn(
            "table-view",
            f'{charts} data-ig="chart" element(s) but only {tables} '
            f'data-ig="table-view" element(s); every chart needs a table view',
        )

    return failures, warnings, info


def format_report(failures, warnings, info, label=""):
    lines = []
    for kind, items in (("FAIL", failures), ("WARN", warnings), ("INFO", info)):
        for it in items:
            where = f"line {it['line']}: " if it.get("line") else ""
            lines.append(f"{kind} [{it['check']}] {where}{it['message']}")
    status = "failed" if failures else "passed"
    lines.append(
        f"check {status}{' for ' + label if label else ''}: "
        f"{len(failures)} failure(s), {len(warnings)} warning(s)"
    )
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Static checks for a single-file infographic page.")
    ap.add_argument("page", help="path to the built HTML page")
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    args = ap.parse_args(argv)
    try:
        with open(args.page, encoding="utf-8") as fh:
            html = fh.read()
    except (OSError, UnicodeDecodeError) as e:
        print(f"cannot read {args.page}: {e}", file=sys.stderr)
        return 2
    failures, warnings, info = run_checks(html)
    if args.json:
        print(
            json.dumps(
                {
                    "page": args.page,
                    "ok": not failures,
                    "failures": failures,
                    "warnings": warnings,
                    "info": info,
                },
                indent=2,
            )
        )
    else:
        print(format_report(failures, warnings, info, args.page))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
