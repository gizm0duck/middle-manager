#!/usr/bin/env python3
# ruff: noqa: E501  (long lines here are page prose in strings; wrapping them hurts reading)
"""Shape the dummy dataset into the explorer template's data file.

Reads ../data/riverton.json (relative to this script), computes the headline, dek, section headings
and limits from the records, asserts each claim, and writes data.json beside this script.

Run: python3 -I prep.py
Then: python3 ../../scripts/build.py --template explorer --data data.json --out explorer.html
"""

import json
import math
import re
import statistics
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "data" / "riverton.json"
OUT = HERE / "data.json"

MONTHS = [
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
]
WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def pct(a, b):
    return round(100 * a / b) if b else 0


def cramers_v(rows, key):
    n = len(rows)
    a = Counter(r[key] for r in rows)
    b = Counter(r["outcome"] for r in rows)
    joint = Counter((r[key], r["outcome"]) for r in rows)
    chi = sum((joint[(v, o)] - a[v] * b[o] / n) ** 2 / (a[v] * b[o] / n) for v in a for o in b)
    k = min(len(a), len(b)) - 1
    return math.sqrt(chi / (n * k)) if k > 0 else 0.0


def main():
    d = json.loads(SRC.read_text())
    src = d["riders"]
    n = len(src)

    # Facets: every categorical attribute becomes a filter row and a small-multiple panel.
    plans = [(slug(p), p) for p in d["plans"]]
    dists = [(slug(b), b) for b in d["distance_bands"]]
    chans = [(slug(c), c) for c in d["channels"]]
    ages = [(slug(a), a) for a in d["age_bands"]]
    hoods = [(h["id"], h["name"]) for h in d["neighborhoods"]]
    ebike = [("yes", "Has access"), ("no", "No access")]
    signed_vals = ["before-2026"] + [f"{d['year']}-{m:02d}" for m in range(1, 13)]
    signed_names = {"before-2026": f"Before {d['year']}"}
    signed_names.update(
        {f"{d['year']}-{m:02d}": f"{MONTHS[m - 1]} {d['year']}" for m in range(1, 13)}
    )

    records = []
    for r in src:
        su = r["signed_up"] if re.match(r"^\d{4}-\d{2}$", r["signed_up"]) else "before-2026"
        hood = next(h for h in d["neighborhoods"] if h["id"] == r["hood"])
        records.append(
            {
                "id": r["id"],
                "name": "Rider " + r["id"].lstrip("r"),
                "outcome": r["outcome"],
                "hood": r["hood"],
                "distance": slug(r["distance"]),
                "plan": slug(r["plan"]),
                "channel": slug(r["channel"]),
                "age": slug(r["age"]),
                "ebike": "yes" if r["ebike_access"] else "no",
                "trips": r["trips"],
                "kind": slug(hood["kind"]),
                "signed": su,
                "rating": r["rating"],
            }
        )

    def share(pred, outcome):
        xs = [r for r in records if pred(r)]
        return pct(sum(r["outcome"] == outcome for r in xs), len(xs)), len(xs)

    best_plan, worst_plan = plans[0][0], plans[-1][0]
    near, far = dists[0][0], dists[-1][0]
    plan_hi, n_hi = share(lambda r: r["plan"] == best_plan, "weekly")
    plan_lo, n_lo = share(lambda r: r["plan"] == worst_plan, "weekly")
    assert plan_hi >= 3 * plan_lo, "headline claims a wide plan gap"
    headline = (
        f"{plan_hi}% of annual members ride most weeks, against {plan_lo}% of day-pass riders"
    )

    far_never, n_far = share(lambda r: r["distance"] == far, "never")
    near_never, _ = share(lambda r: r["distance"] == near, "never")
    assert far_never > 2 * near_never, "dek claims far riders never ride much more often"

    facet_names = {
        "hood": "neighborhood",
        "distance": "distance to the nearest dock",
        "plan": "plan",
        "channel": "signup channel",
        "age": "age",
        "ebike": "e-bike access",
    }
    ranked = sorted(facet_names, key=lambda k: -cramers_v(records, k))
    assert ranked[:2] == ["plan", "distance"], (
        f"panel heading assumes plan and distance lead; got {ranked}"
    )
    v = {k: cramers_v(records, k) for k in ranked}
    assert v[ranked[1]] > 2 * v[ranked[-2]], "heading says the top two sort riders far more"
    panels_title = (
        f"{facet_names[ranked[0]].capitalize()} and {facet_names[ranked[1]]} sort riders far more "
        f"than {facet_names[ranked[-2]]} or {facet_names[ranked[-1]]} do"
    )

    wins = 0
    for hid, _ in hoods:
        a = [r["trips"] for r in records if r["hood"] == hid and r["distance"] == near]
        b = [r["trips"] for r in records if r["hood"] == hid and r["distance"] == far]
        if a and b and statistics.median(a) > statistics.median(b):
            wins += 1
    where = f"all {WORDS[len(hoods)]}" if wins == len(hoods) else f"{wins} of {len(hoods)}"
    assert wins >= len(hoods) - 1, "dot heading claims the pattern holds nearly everywhere"
    dots_title = f"In {where} neighborhoods, riders within 250 m of a dock take more trips than riders over 1 km away"

    # The plan and distance tangle, for the limits.
    near2 = {dists[0][0], dists[1][0]}

    def near_share(p):
        g = [r for r in records if r["plan"] == p]
        return sum(r["distance"] in near2 for r in g) / len(g)

    a, b = near_share(best_plan), near_share(worst_plan)
    tangle = (
        f"Plan and distance are not a proxy for each other: {round(100 * a)}% of annual members live within "
        f"500 m of a dock, and so do {round(100 * b)}% of day-pass riders. Filter to one distance band to check."
        if abs(a - b) < 0.1
        else f"Plan and distance are tangled: {round(100 * a)}% of annual members live within 500 m of a dock, "
        f"against {round(100 * b)}% of day-pass riders. Filter to one distance band to see how much of the "
        f"plan gap remains."
    )

    labels = {
        "hood": dict(hoods),
        "distance": dict(dists),
        "plan": dict(plans),
        "channel": dict(chans),
        "age": dict(ages),
        "ebike": dict(ebike),
        "signed": signed_names,
        "kind": {slug(h["kind"]): h["kind"] for h in d["neighborhoods"]},
    }
    short = {
        "Under 250 m": "< 250 m",
        "250 to 500 m": "250 to 500 m",
        "500 m to 1 km": "500 m to 1 km",
        "Over 1 km": "> 1 km",
    }
    assert set(short) == set(d["distance_bands"]), "short distance names cover every band"
    out = {
        "meta": {
            "title": headline,
            "dek": (
                f"Each of {d['system']}' {n:,} registered riders lands in one of five outcomes, from riding most "
                f"weeks to never riding, based on their trips in {d['year']}. {far_never}% of riders who live over "
                f"1 km from a dock never ride at all. Click any outcome or filter chip and every panel, chart and "
                f"row below follows."
            ),
            "simulated": True,
            "source": f"{d['system']} rider records (a made-up bike-share network)",
            "period": f"January to December {d['year']}",
            "limits": [
                f"Outcomes come from weeks and months ridden in {d['year']} (see each tile for the rule). The record "
                "has a year's trip count, not when in the year the trips happened, so a rider who stopped in May and "
                "one who started in May can share an outcome.",
                tangle,
                "Distance is from the rider's home to the nearest dock, recorded as one of four bands; the exact "
                "distance is not in the record.",
                "The record does not say what the 1 to 5 rating rates, so it appears in the rider record but nowhere "
                "in the analysis.",
            ],
        },
        "noun": {"one": "rider", "many": "riders"},
        "outcome": {
            "name": "Outcome",
            "levels": [
                dict(o, short=s, slot=c)
                for o, s, c in zip(
                    d["outcomes"],
                    ["Most weeks", "Most months", "Now and then", "Tried once", "Never rode"],
                    [1, 3, 4, 5, 7],
                    strict=True,
                )
            ],
            "summary": {
                "high": {"levels": ["weekly", "monthly"], "phrase": "rode at least most months"},
                "low": {"levels": ["once", "never"], "phrase": "rode in one month or not at all"},
            },
        },
        "facets": [
            {
                "id": "hood",
                "name": "Neighborhood",
                "column": "Neighborhood",
                "title": "By neighborhood",
                "values": [h for h, _ in hoods],
                "notes": {h["id"]: "e-bike pilot" for h in d["neighborhoods"] if h["pilot"]},
            },
            {
                "id": "distance",
                "name": "Distance to nearest dock",
                "column": "Distance",
                "title": "By distance to the nearest dock",
                "values": [k for k, _ in dists],
                "shortValues": {k: short[v] for k, v in dists},
            },
            {"id": "plan", "name": "Plan", "title": "By plan", "values": [k for k, _ in plans]},
            {
                "id": "channel",
                "name": "Signup channel",
                "title": "By signup channel",
                "values": [k for k, _ in chans],
            },
            {
                "id": "age",
                "name": "Age band",
                "column": "Age",
                "title": "By age band",
                "values": [k for k, _ in ages],
            },
            {
                "id": "ebike",
                "name": "E-bike access",
                "column": "E-bike",
                "title": "By e-bike access",
                "values": ["yes", "no"],
            },
        ],
        "measure": {
            "key": "trips",
            "name": "Trips",
            "axis": f"Trips per rider in {d['year']}",
            "unit": "trips",
        },
        "fields": [
            {"key": "kind", "name": "Neighborhood type", "kind": "category", "list": False},
            {"key": "signed", "name": "Signed up", "kind": "category", "values": signed_vals},
            {
                "key": "rating",
                "name": "Rating (1 to 5)",
                "column": "Rating",
                "kind": "number",
                "dp": 1,
            },
        ],
        "sections": {
            "panels": {"title": panels_title},
            "dots": {
                "title": dots_title,
                "group": "hood",
                "split": "distance",
                "note": "{group}: median {a} trips under 250 m, {b} over 1 km",
            },
            "list": {"title": "Every rider in view, one row each"},
        },
        "reader": {"peers": ["plan", "distance"]},
        "labels": labels,
        "records": records,
    }
    OUT.write_text(json.dumps(out, indent=1))
    print("wrote", OUT)
    print("headline:", headline, f"(n={n_hi}, {n_lo})")
    print("facet order:", [(k, round(v[k], 3)) for k in ranked])
    print("panels:", panels_title)
    print("dots:", dots_title)


if __name__ == "__main__":
    main()
