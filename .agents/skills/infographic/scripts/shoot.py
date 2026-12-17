#!/usr/bin/env python3
# ruff: noqa: E501  (the long lines are in the embedded JavaScript harness)
"""Screenshot an infographic page in light, dark and narrow layouts with headless Chrome.

Usage:
    python3 shoot.py page.html --out shots/ [--state "#step-3" | --state "?metric=cost"]
                     [--click "<css selector>"]... [--wait 1500] [--chrome /path/to/chrome]
                     [--width 1400]

Writes to --out:
    light.png, dark.png, narrow.png   full-page screenshots
    light_0.png, light_1.png, ...     1800 px bands of each (needs Pillow; skipped without it)
    errors.txt                        JavaScript errors and failed clicks (empty when clean)

How it works: a temporary copy of the page gets a harness script at the top of
<head>. The harness records error and unhandledrejection events, applies
--state after load, dispatches each --click in order, then writes the errors
into a hidden <pre id="ig-errors"> and the page height into an attribute. A
--dump-dom pass reads those, then a second pass takes the screenshot at the
measured height (capped at 16000 px).

State: the hash or query is also put in the page URL, so templates can read it
at startup from location.hash or location.search. The raw string is exposed as
window.__igState. After load, a hash state is set on location.hash and a
hashchange event is dispatched, and a query state is applied with
history.replaceState where the browser allows it. An "ig:state" event with the
raw string as event.detail is dispatched on window in both cases.

No network: the copy also gets check.py's Content-Security-Policy at the top
of <head>, ahead of the harness, so a page that lacks the policy is held to it
anyway. Every request the policy refuses is a page error (the harness listens
for securitypolicyviolation), and so is a resource that fails to load. Chrome
itself runs with every host name unresolvable and every request sent to a proxy
that is not there, so nothing reaches the network even if a policy allowed it.

Dark: Chrome runs with --force-dark-mode and preferredColorScheme=0, and the
harness sets data-theme="dark" on <html>.

Narrow: a wrapper page frames the copy at 420 px wide so media queries apply.
The screenshot pass starts the frame at the height the first pass measured, the
way light and dark start at it, so a page sized in viewport units lays out once
at that height. (A frame grown after load would be captured before the page
could redraw for its new height.)

Chrome lookup order: --chrome, the CHROME environment variable, the usual
macOS app locations, then google-chrome, google-chrome-stable, chromium,
chromium-browser and chrome on PATH.

Exit code 0 when no errors were caught, 1 when there were errors, 2 for setup
problems such as Chrome not being found or failing to run.
"""

import argparse
import html as htmllib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
sys.dont_write_bytecode = True

from check import REQUIRED_CSP  # noqa: E402

MAX_HEIGHT = 16000
BAND = 1800
NARROW = 420
CLICK_GAP_MS = 300

MAC_APPS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
]
#: Chrome flags that keep every request off the network: no host name resolves,
#: and every request, loopback included, goes to a proxy on a port nothing serves.
NETWORK_BLOCK = [
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--proxy-server=http://127.0.0.1:9",
    "--proxy-bypass-list=<-loopback>",
]
PATH_NAMES = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"]

HARNESS = r"""<meta http-equiv="Content-Security-Policy" content="__CSP__">
<style data-ig="harness">*,*::before,*::after{transition:none!important;animation:none!important}</style>
<script data-ig="harness">
(function () {
  var C = __CONFIG__;
  var errs = [];
  window.__igErrors = errs;
  window.__igState = C.state || "";
  function tidy(text) {
    return String(text).replace(/file:\/\/[^\s)]*\/([^\/\s):?#]+)[^\s):]*:(\d+)/g, function (all, f, n) {
      n = +n;
      return f + ":" + (f === C.file && n > C.offset ? n - C.offset : n);
    });
  }
  function msg(x) {
    if (x && x.stack) return tidy(String(x.stack).split("\n").slice(0, 3).join(" | "));
    try { return typeof x === "string" ? x : JSON.stringify(x); } catch (e) { return String(x); }
  }
  window.addEventListener("error", function (e) {
    var t = e.target;
    if (t && t !== window && t.tagName) {
      errs.push("resource failed to load: <" + t.tagName.toLowerCase() + "> " + (t.src || t.href || ""));
      return;
    }
    var file = e.filename ? e.filename.split("/").pop().split(/[?#]/)[0] : "";
    var line = e.lineno;
    if (file === C.file && line > C.offset) line -= C.offset;
    var where = file ? " (" + file + ":" + line + ":" + e.colno + ")" : "";
    errs.push("error: " + (e.message || msg(e.error)) + where);
  }, true);
  document.addEventListener("securitypolicyviolation", function (e) {
    errs.push("blocked request (Content-Security-Policy " + e.effectiveDirective + "): " +
      (e.blockedURI || "inline"));
  }, true);
  window.addEventListener("unhandledrejection", function (e) {
    errs.push("unhandled rejection: " + msg(e.reason));
  });
  var root = document.documentElement;
  if (C.dark) root.setAttribute("data-theme", "dark");

  function applyState() {
    var s = C.state;
    if (!s) return;
    try {
      if (s.charAt(0) === "#") {
        if (location.hash !== s) location.hash = s;
        window.dispatchEvent(new HashChangeEvent("hashchange"));
      } else if (location.search !== s) {
        history.replaceState(history.state, "", s + location.hash);
      }
    } catch (e) {
      /* file: URLs may refuse replaceState; the query is already in the URL */
    }
    window.dispatchEvent(new CustomEvent("ig:state", { detail: s }));
  }

  function finish() {
    if (C.dark) root.setAttribute("data-theme", "dark");
    var pre = document.getElementById("ig-errors");
    if (!pre) {
      pre = document.createElement("pre");
      pre.id = "ig-errors";
      pre.hidden = true;
      pre.style.display = "none";
      (document.body || root).appendChild(pre);
    }
    pre.textContent = errs.join("\n");
    var h = Math.max(root.scrollHeight, document.body ? document.body.scrollHeight : 0);
    root.setAttribute("data-ig-height", String(h));
    root.setAttribute("data-ig-done", "1");
    if (window.parent !== window) {
      try { window.parent.postMessage({ igDone: true, errors: errs, height: h }, "*"); } catch (e) {}
    }
  }

  function clickAt(i) {
    if (i >= C.clicks.length) { setTimeout(finish, C.wait); return; }
    var sel = C.clicks[i];
    var el = null, bad = false;
    try { el = document.querySelector(sel); } catch (e) { bad = true; errs.push("click: invalid selector: " + sel); }
    if (!el) {
      if (!bad) errs.push("click: selector not found: " + sel);
    } else {
      try {
        el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, view: window }));
      } catch (e) { errs.push("click " + sel + ": " + msg(e)); }
    }
    setTimeout(function () { clickAt(i + 1); }, C.gap);
  }

  window.addEventListener("load", function () {
    if (C.dark) root.setAttribute("data-theme", "dark");
    setTimeout(function () { applyState(); setTimeout(function () { clickAt(0); }, C.gap); }, 50);
  });
})();
</script>
"""

WRAPPER = """<!doctype html>
<html><head><meta charset="utf-8"><title>narrow</title>
<style>html,body{margin:0;padding:0;background:#888}iframe{display:block;border:0;width:__W__px;height:__H__px}</style>
<script>
window.addEventListener("message", function (e) {
  var d = e.data || {};
  if (!d.igDone) return;
  var f = document.getElementById("f");
  f.style.height = d.height + "px";
  document.getElementById("ig-errors").textContent = (d.errors || []).join("\\n");
  var h = document.documentElement.scrollHeight;
  document.documentElement.setAttribute("data-ig-height", String(Math.max(h, d.height)));
  document.documentElement.setAttribute("data-ig-done", "1");
});
</script>
</head><body>
<iframe id="f" src="__SRC__"></iframe>
<pre id="ig-errors" hidden style="display:none"></pre>
</body></html>
"""


def find_chrome(explicit):
    candidates = []
    if explicit:
        candidates.append(explicit)
    if os.environ.get("CHROME"):
        candidates.append(os.environ["CHROME"])
    home = os.path.expanduser("~")
    for app in MAC_APPS:
        candidates += [app, home + app]
    for name in PATH_NAMES:
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def narrow_wrapper(src, height):
    """The page that frames the copy at NARROW px wide, starting at `height` px tall."""
    return (
        WRAPPER.replace("__W__", str(NARROW))
        .replace("__H__", str(int(height)))
        .replace("__SRC__", htmllib.escape(src))
    )


def harness_for(cfg):
    """The harness with its config and policy filled in, safe inside <script> and an attribute."""
    config = json.dumps(cfg).replace("</", "<\\/").replace("<!--", "\\u003c!--")
    return HARNESS.replace("__CSP__", htmllib.escape(REQUIRED_CSP)).replace("__CONFIG__", config)


def chrome_args(binary, profile, budget, url, width, height, dark, screenshot=None):
    """The Chrome command line for one pass; the network is always blocked."""
    args = [
        binary,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        "--run-all-compositor-stages-before-draw",
        *NETWORK_BLOCK,
        f"--user-data-dir={profile}",
        f"--virtual-time-budget={budget}",
        f"--window-size={width},{height}",
    ]
    if dark:
        args += ["--force-dark-mode", "--blink-settings=preferredColorScheme=0"]
    else:
        args += ["--blink-settings=preferredColorScheme=1"]
    args += [f"--screenshot={screenshot}"] if screenshot else ["--dump-dom"]
    args.append(url)
    return args


def inject(page, harness):
    m = re.search(r"<head\b[^>]*>", page, re.I)
    if m:
        return page[: m.end()] + "\n" + harness + page[m.end() :]
    m = re.search(r"<html\b[^>]*>", page, re.I)
    if m:
        return page[: m.end()] + "\n<head>" + harness + "</head>" + page[m.end() :]
    return harness + page


class Chrome:
    def __init__(self, binary, workdir, budget_ms):
        self.binary = binary
        self.profile = os.path.join(workdir, "profile")
        self.budget = budget_ms

    def run(self, url, width, height, dark, screenshot=None):
        args = chrome_args(
            self.binary, self.profile, self.budget, url, width, height, dark, screenshot
        )
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Chrome timed out on {url}") from None
        except OSError as e:
            raise RuntimeError(f"could not start Chrome ({self.binary}): {e}") from e
        if screenshot:
            if not os.path.isfile(screenshot):
                raise RuntimeError(
                    f"Chrome wrote no screenshot (exit {p.returncode}): {p.stderr.strip()[-600:]}"
                )
            return None
        if p.returncode != 0 and not p.stdout:
            raise RuntimeError(
                f"Chrome --dump-dom failed (exit {p.returncode}): {p.stderr.strip()[-600:]}"
            )
        return p.stdout


def read_dom(dom):
    done = re.search(r'data-ig-done="1"', dom) is not None
    m = re.search(r'data-ig-height="(\d+)"', dom)
    height = int(m.group(1)) if m else None
    m = re.search(r'<pre[^>]*\bid="ig-errors"[^>]*>(.*?)</pre>', dom, re.S)
    errors = [ln for ln in htmllib.unescape(m.group(1)).split("\n") if ln.strip()] if m else []
    return done, height, errors


def cut_bands(png, name, out_dir):
    try:
        from PIL import Image
    except ImportError:
        return None
    for old in Path(out_dir).glob(f"{name}_*.png"):
        old.unlink()
    paths = []
    with Image.open(png) as im:
        w, h = im.size
        for i, top in enumerate(range(0, h, BAND)):
            p = os.path.join(out_dir, f"{name}_{i}.png")
            im.crop((0, top, w, min(h, top + BAND))).save(p)
            paths.append(p)
    return paths


def main(argv=None):
    ap = argparse.ArgumentParser(description="Screenshot an infographic page with headless Chrome.")
    ap.add_argument("page", help="path to the built HTML page")
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument(
        "--state", help='"#hash" or "?query=value" to force a state before the screenshot'
    )
    ap.add_argument(
        "--click", action="append", default=[], help="CSS selector to click, repeatable, in order"
    )
    ap.add_argument(
        "--wait", type=int, default=1000, help="ms to wait after the last click (default 1000)"
    )
    ap.add_argument("--chrome", help="path to Chrome or Chromium")
    ap.add_argument(
        "--width", type=int, default=1400, help="page width for light and dark (default 1400)"
    )
    args = ap.parse_args(argv)

    if args.state and args.state[0] not in "#?":
        print('--state must start with "#" or "?"', file=sys.stderr)
        return 2
    page_path = os.path.abspath(args.page)
    if not os.path.isfile(page_path):
        print(f"no such page: {args.page}", file=sys.stderr)
        return 2
    chrome = find_chrome(args.chrome)
    if not chrome:
        print(
            "Chrome or Chromium not found. Install one, or pass --chrome <path> or set CHROME.",
            file=sys.stderr,
        )
        return 2
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)

    with open(page_path, encoding="utf-8") as fh:
        page = fh.read()

    budget = 1500 + 50 + CLICK_GAP_MS * (len(args.click) + 1) + args.wait + 1000
    work = tempfile.mkdtemp(prefix="ig-shoot-")
    results = {}
    all_errors = {}
    try:
        chrome_runner = Chrome(chrome, work, budget)
        suffix = args.state or ""
        fname = os.path.basename(page_path)
        for variant in ("light", "dark"):
            cfg = {
                "state": args.state or "",
                "clicks": args.click,
                "wait": args.wait,
                "gap": CLICK_GAP_MS,
                "dark": variant == "dark",
                "file": fname,
                "offset": HARNESS.count("\n") + 1,
            }
            os.makedirs(os.path.join(work, variant))
            copy = os.path.join(work, variant, fname)
            with open(copy, "w", encoding="utf-8") as fh:
                fh.write(inject(page, harness_for(cfg)))
            results[variant] = (Path(copy).as_uri() + suffix, args.width, variant == "dark")

        narrow_src = "../light/" + quote(fname) + suffix
        os.makedirs(os.path.join(work, "narrow"))
        wrapper = os.path.join(work, "narrow", "narrow.html")
        with open(wrapper, "w", encoding="utf-8") as fh:
            fh.write(narrow_wrapper(narrow_src, 900))
        results["narrow"] = (Path(wrapper).as_uri(), NARROW, False)

        summary = []
        for name, (url, width, dark) in results.items():
            dom = chrome_runner.run(url, width, 900, dark)
            done, height, errors = read_dom(dom)
            if not done:
                errors.append(
                    "harness did not finish within the time budget; the page may hang, "
                    "or try a larger --wait"
                )
            for e in errors:
                all_errors.setdefault(e, []).append(name)
            h = min(max(height or 900, 200), MAX_HEIGHT)
            if name == "narrow":
                with open(wrapper, "w", encoding="utf-8") as fh:
                    fh.write(narrow_wrapper(narrow_src, h))
            png = os.path.join(out_dir, f"{name}.png")
            if os.path.exists(png):
                os.unlink(png)
            chrome_runner.run(url, width, h, dark, screenshot=png)
            capped = " (capped)" if height and height > MAX_HEIGHT else ""
            bands = cut_bands(png, name, out_dir)
            summary.append((name, png, width, h, capped, bands))
    except RuntimeError as e:
        print(f"shoot failed: {e}", file=sys.stderr)
        return 2
    finally:
        shutil.rmtree(work, ignore_errors=True)

    err_lines = [f"[{', '.join(v)}] {k}" for k, v in all_errors.items()]
    err_path = os.path.join(out_dir, "errors.txt")
    with open(err_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(err_lines) + ("\n" if err_lines else ""))

    print(f"chrome: {chrome}")
    for name, png, width, h, capped, bands in summary:
        if bands is None:
            extra = "full image only (install Pillow to cut 1800 px bands)"
        else:
            extra = f"{len(bands)} band(s): {name}_0.png to {name}_{len(bands) - 1}.png"
        print(f"{name}: {png} ({width}x{h}{capped}), {extra}")
    print(f"errors: {len(err_lines)} -> {err_path}")
    for ln in err_lines:
        print(f"  {ln}")
    return 1 if err_lines else 0


if __name__ == "__main__":
    sys.exit(main())
