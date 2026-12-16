#!/usr/bin/env python3
"""Build a single-file infographic page from a template and a data file.

Usage:
    python3 build.py --template <name or path> --data <data.json> --out <page.html>
                     [--css extra.css] [--js extra.js] [--no-check]

--template takes a name such as "explorer", resolved against the skill's own
templates/ folder (next to this scripts/ folder), or a path to an .html file.
The schema is the file beside the template named <name>.schema.json.

Placeholders replaced in the template:
    /*@house*/      contents of assets/house.css (inside a <style> tag)
    /*@charts*/     contents of assets/charts.js (inside a <script> tag)
    /*@data*/       the data as JSON, inside
                    <script id="ig-data" type="application/json">/*@data*/</script>
                    with "</" written as "<\\/" so it cannot close the tag
    /*@extra-css*/  contents of the --css file (empty when not given)
    /*@extra-js*/   contents of the --js file (empty when not given)

Mark the library tags so check.py skips them for wording checks:
    <style data-ig="lib">/*@house*/</style>
    <script data-ig="lib">/*@charts*/</script>
The inlined library text is also wrapped in /*ig-lib:start*/ ... /*ig-lib:end*/.

The data is validated against the schema first (a JSON Schema subset: type,
required, properties, items, enum, const, minItems, maxItems, minLength,
pattern, minimum, maximum, additionalProperties, anyOf, oneOf and local $ref).
Every template also requires meta.title, meta.dek and meta.simulated.
After writing the page it runs check.py and exits 1 if any check fails,
unless --no-check is given. Exit code 2 means the build itself failed.
"""

import argparse
import json
import os
import re
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)
sys.dont_write_bytecode = True

import check  # noqa: E402

PLACEHOLDER = re.compile(r"/\*@(house|charts|data|extra-css|extra-js)\*/")
LIB_START = "/*ig-lib:start*/"
LIB_END = "/*ig-lib:end*/"

SUPPORTED = {
    "type",
    "required",
    "properties",
    "items",
    "enum",
    "const",
    "minItems",
    "maxItems",
    "minLength",
    "pattern",
    "minimum",
    "maximum",
    "additionalProperties",
    "anyOf",
    "oneOf",
    "$ref",
    "definitions",
    "$defs",
    "$schema",
    "$id",
    "$comment",
    "title",
    "description",
    "default",
    "examples",
}


class BuildError(Exception):
    pass


# ---------------------------------------------------------------- validation


def type_name(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def type_matches(v, t):
    actual = type_name(v)
    if t == "number":
        return actual in ("number", "integer")
    if t == "integer":
        return actual == "integer" or (actual == "number" and float(v).is_integer())
    return actual == t


def child_path(path, key):
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key)}]"


class Validator:
    def __init__(self, root):
        self.root = root
        self.ignored = set()

    def resolve(self, ref):
        if not ref.startswith("#/"):
            raise BuildError(
                f"schema $ref {ref!r} is not supported; only local refs like #/$defs/name"
            )
        node = self.root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                raise BuildError(f"schema $ref {ref!r} does not resolve")
            node = node[part]
        return node

    def validate(self, value, schema, path="data"):
        errors = []
        if schema is True or schema is None:
            return errors
        if schema is False:
            return [f"{path}: not allowed here"]
        for k in schema:
            if k not in SUPPORTED:
                self.ignored.add(k)
        if "$ref" in schema:
            errors += self.validate(value, self.resolve(schema["$ref"]), path)

        t = schema.get("type")
        if t is not None:
            types = t if isinstance(t, list) else [t]
            if not any(type_matches(value, x) for x in types):
                return errors + [f"{path}: expected {' or '.join(types)}, got {type_name(value)}"]

        if "enum" in schema and value not in schema["enum"]:
            allowed = ", ".join(json.dumps(x) for x in schema["enum"])
            errors.append(f"{path}: {json.dumps(value)} is not one of {allowed}")
        if "const" in schema and value != schema["const"]:
            errors.append(f"{path}: expected {json.dumps(schema['const'])}")

        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                errors.append(f"{path}: expected at least {schema['minLength']} character(s)")
            if "pattern" in schema and not re.search(schema["pattern"], value):
                errors.append(f"{path}: {json.dumps(value)} does not match /{schema['pattern']}/")
        if type_name(value) in ("integer", "number"):
            if "minimum" in schema and value < schema["minimum"]:
                errors.append(f"{path}: {value} is below the minimum {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                errors.append(f"{path}: {value} is above the maximum {schema['maximum']}")

        if isinstance(value, dict):
            props = schema.get("properties", {})
            for req in schema.get("required", []):
                if req not in value:
                    errors.append(f"{child_path(path, req)}: required but missing")
            extra = schema.get("additionalProperties", True)
            for k, v in value.items():
                p = child_path(path, k)
                if k in props:
                    errors += self.validate(v, props[k], p)
                elif extra is False:
                    errors.append(
                        f"{p}: unexpected property (allowed: {', '.join(sorted(props)) or 'none'})"
                    )
                elif isinstance(extra, dict):
                    errors += self.validate(v, extra, p)

        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                errors.append(
                    f"{path}: expected at least {schema['minItems']} item(s), got {len(value)}"
                )
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                errors.append(
                    f"{path}: expected at most {schema['maxItems']} item(s), got {len(value)}"
                )
            items = schema.get("items")
            if isinstance(items, dict):
                for i, v in enumerate(value):
                    errors += self.validate(v, items, f"{path}[{i}]")
            elif isinstance(items, list):
                for i, (v, s) in enumerate(zip(value, items, strict=False)):
                    errors += self.validate(v, s, f"{path}[{i}]")

        for key in ("anyOf", "oneOf"):
            if key in schema:
                results = [self.validate(value, s, path) for s in schema[key]]
                passing = sum(1 for r in results if not r)
                if passing == 0:
                    best = min(results, key=len)
                    errors.append(f"{path}: matches none of the {key} options; closest: {best[0]}")
                elif key == "oneOf" and passing > 1:
                    errors.append(f"{path}: matches {passing} oneOf options, expected exactly one")
        return errors


def meta_errors(data):
    if not isinstance(data, dict):
        return [f"data: expected object, got {type_name(data)}"]
    meta = data.get("meta")
    if meta is None:
        return ["data.meta: required but missing (needs title, dek and simulated)"]
    if not isinstance(meta, dict):
        return [f"data.meta: expected object, got {type_name(meta)}"]
    errors = []
    for key in ("title", "dek"):
        if key not in meta:
            errors.append(f"data.meta.{key}: required but missing")
        elif not isinstance(meta[key], str) or not meta[key].strip():
            errors.append(f"data.meta.{key}: expected a non-empty string")
    if "simulated" not in meta:
        errors.append(
            "data.meta.simulated: required but missing (true for dummy data, false for real data)"
        )
    elif not isinstance(meta["simulated"], bool):
        errors.append(f"data.meta.simulated: expected boolean, got {type_name(meta['simulated'])}")
    return errors


# ---------------------------------------------------------------- building


def resolve_template(arg):
    if os.path.isfile(arg):
        path = os.path.abspath(arg)
    else:
        name = arg[:-5] if arg.endswith(".html") else arg
        path = os.path.join(SKILL_DIR, "templates", name + ".html")
        if not os.path.isfile(path):
            tdir = os.path.join(SKILL_DIR, "templates")
            names = (
                sorted(f[:-5] for f in os.listdir(tdir) if f.endswith(".html"))
                if os.path.isdir(tdir)
                else []
            )
            raise BuildError(f"template {arg!r} not found; available: {', '.join(names) or 'none'}")
    base = path[:-5] if path.endswith(".html") else path
    return path, base + ".schema.json"


def read(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError as e:
        raise BuildError(f"cannot read {what} {path}: {e}") from e


def guard(text, closer, what):
    if re.search(re.escape(closer), text, re.I):
        raise BuildError(
            f"{what} contains {closer!r}, which would end the tag early; "
            f"write it as {closer[0] + chr(92) + closer[1:]!r}"
        )
    return text


def data_json(data):
    s = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return s.replace("</", "<\\/").replace("<!--", "\\u003c!--")


def build(template_arg, data_path, out_path, css_path=None, js_path=None):
    template_path, schema_path = resolve_template(template_arg)
    template = read(template_path, "template")

    raw = read(data_path, "data file")
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise BuildError(f"{data_path} is not valid JSON: {e}") from e

    errors = []
    notes = []
    if os.path.isfile(schema_path):
        try:
            schema = json.loads(read(schema_path, "schema"))
        except ValueError as e:
            raise BuildError(f"{schema_path} is not valid JSON: {e}") from e
        v = Validator(schema)
        errors += v.validate(data, schema)
        if v.ignored:
            notes.append(f"schema keywords not checked: {', '.join(sorted(v.ignored))}")
    else:
        notes.append(f"no schema at {schema_path}; only meta was checked")
    errors += [e for e in meta_errors(data) if e not in errors]
    if errors:
        raise BuildError("data does not match the template schema:\n  " + "\n  ".join(errors))

    found = set(PLACEHOLDER.findall(template))
    if "data" not in found:
        raise BuildError(
            "template has no /*@data*/ placeholder; expected "
            '<script id="ig-data" type="application/json">/*@data*/</script>'
        )

    def asset(name):
        return read(os.path.join(SKILL_DIR, "assets", name), "asset")

    values = {"data": data_json(data), "extra-css": "", "extra-js": ""}
    if "house" in found:
        values["house"] = (
            LIB_START + "\n" + guard(asset("house.css"), "</style", "house.css") + "\n" + LIB_END
        )
    if "charts" in found:
        values["charts"] = (
            LIB_START + "\n" + guard(asset("charts.js"), "</script", "charts.js") + "\n" + LIB_END
        )
    for key, path, closer, tag, flag in (
        ("extra-css", css_path, "</style", "style", "--css"),
        ("extra-js", js_path, "</script", "script", "--js"),
    ):
        if not path:
            continue
        text = guard(read(path, f"{flag} file"), closer, path)
        if key in found:
            values[key] = text
        else:
            anchor = "</head>" if tag == "style" else "</body>"
            notes.append(f"template has no /*@{key}*/ placeholder; added a <{tag}> before {anchor}")
            block = f"<{tag}>\n{text}\n</{tag}>\n"
            i = template.lower().rfind(anchor)
            template = template[:i] + block + template[i:] if i >= 0 else template + block

    for name in ("house", "charts"):
        if name in found:
            m = re.search(r"<(style|script)\b([^>]*)>[^<]*/\*@" + name + r"\*/", template, re.I)
            if m and 'data-ig="lib"' not in m.group(2):
                notes.append(f'the tag holding /*@{name}*/ should carry data-ig="lib"')

    page = PLACEHOLDER.sub(lambda m: values[m.group(1)], template)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return page, notes, template_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build a single-file infographic page.")
    ap.add_argument(
        "--template", required=True, help="template name (in templates/) or path to an .html file"
    )
    ap.add_argument("--data", required=True, help="data JSON file")
    ap.add_argument("--out", required=True, help="output HTML file")
    ap.add_argument("--css", help="extra CSS file for /*@extra-css*/")
    ap.add_argument("--js", help="extra JS file for /*@extra-js*/")
    ap.add_argument(
        "--no-check", action="store_true", help="do not fail the build on check.py failures"
    )
    args = ap.parse_args(argv)

    try:
        page, notes, template_path = build(args.template, args.data, args.out, args.css, args.js)
    except BuildError as e:
        print(f"build failed: {e}", file=sys.stderr)
        return 2
    for n in notes:
        print(f"note: {n}")
    print(f"built {args.out} from {template_path} ({len(page.encode('utf-8')):,} bytes)")

    failures, warnings, info = check.run_checks(page)
    print(check.format_report(failures, warnings, info, args.out))
    if failures and not args.no_check:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
