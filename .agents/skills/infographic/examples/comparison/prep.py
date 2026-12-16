#!/usr/bin/env python3
# ruff: noqa: E501  (long lines here are page prose in strings; wrapping them hurts reading)
"""Shape the example dataset for the comparison template.

Reads ../data/riverton.json (relative to this script), computes the headline, dek, section headings,
recommendation and limits from the data, asserts each headline claim, and writes data.json next to
this script. The page recomputes every chart, tile and annotation from the same data.

Run: python3 -I prep.py
"""

import json
import re
import statistics
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "data" / "riverton.json"
OUT = HERE / "data.json"

PRIMARY = "trips"
MEASURES = [
    {
        "id": "minutes",
        "src": "avg_minutes",
        "name": "Ride length",
        "short": "Ride",
        "kind": "diff",
        "pool": "weighted",
        "better": "higher",
        "judged": True,
        "format": "num",
        "dp": 1,
        "unit": " min",
        "higher": "longer rides",
        "lower": "shorter rides",
        "threshold": 0.15,
        "sub": "average minutes, change against control",
    },
    {
        "id": "empty",
        "src": "empty_pct",
        "name": "Empty-dock hours",
        "short": "Empty",
        "kind": "diff",
        "pool": "mean",
        "better": "lower",
        "format": "share",
        "dp": 1,
        "higher": "more empty hours",
        "lower": "fewer empty hours",
        "threshold": 0.3,
        "sub": "share of hours with no bike, change against control",
    },
    {
        "id": "cost",
        "src": "cost_per_trip",
        "name": "Cost per trip",
        "short": "Cost",
        "kind": "ratio",
        "pool": "weighted",
        "better": "lower",
        "format": "money",
        "dp": 2,
        "higher": "costlier",
        "lower": "cheaper",
        "threshold": 0.02,
        "cost": True,
        "sub": "running cost per trip, change against control",
    },
]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def window(s, key):
    w = s[key]
    out = {PRIMARY: w["trips_per_week"]}
    for m in MEASURES:
        v = w[m["src"]]
        # The generator's noise can push a share of hours slightly below zero; a share cannot be negative.
        out[m["id"]] = max(0.0, v) if m["format"] == "share" else v
    return out


def pool(units, k):
    t = sum(u[k][PRIMARY] for u in units)
    out = {"t": t}
    for m in MEASURES:
        if m["pool"] == "mean":
            out[m["id"]] = statistics.mean(u[k][m["id"]] for u in units)
        else:
            out[m["id"]] = sum(u[k][m["id"]] * u[k][PRIMARY] for u in units) / t
    out["cost_total"] = out["cost"] * t
    return out


def compare(T, C):
    tb, ta, cb, ca = pool(T, "before"), pool(T, "after"), pool(C, "before"), pool(C, "after")
    ratio = ca["t"] / cb["t"]
    r = {
        "tb": tb,
        "ta": ta,
        "cb": cb,
        "ca": ca,
        "ratio": ratio,
        "lift": ta["t"] / tb["t"] / ratio - 1,
        "extra": ta["t"] - tb["t"] * ratio,
    }
    for m in MEASURES:
        i = m["id"]
        r[i] = (
            (ta[i] / tb[i]) / (ca[i] / cb[i]) - 1
            if m["kind"] == "ratio"
            else (ta[i] - tb[i]) - (ca[i] - cb[i])
        )
    r["extra_cost"] = ta["cost_total"] - tb["cost_total"] * (ca["cost_total"] / cb["cost_total"])
    return r


def sd(a):
    m = statistics.mean(a)
    return statistics.mean([(v - m) ** 2 for v in a]) ** 0.5


def nice(iso):
    d = date.fromisoformat(iso)
    return f"{d.strftime('%B')} {d.day}"


def join(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def main():
    d = json.loads(SRC.read_text())
    hoods = {h["id"]: h for h in d["neighborhoods"]}
    p = d["pilot"]
    bw, aw = p["before_weeks"], p["after_weeks"]

    units = []
    for s in d["stations"]:
        units.append(
            {
                "id": s["id"],
                "name": s["name"],
                "group": "treatment" if s["pilot"] else "control",
                "segment": s["hood"],
                "kind": slug(s["type"]),
                "series": s["weekly_trips"],
                "before": window(s, "pilot_before"),
                "after": window(s, "pilot_after"),
                "info": [
                    ["Docks", str(s["docks"])],
                    ["Opened", str(s["opened"])],
                    ["Trips in the year", f"{s['trips']:,}"],
                    ["Revenue per trip, year", f"${s['revenue'] / max(1, s['trips']):.2f}"],
                ],
            }
        )
    T = [u for u in units if u["group"] == "treatment"]
    C = [u for u in units if u["group"] == "control"]
    r = compare(T, C)
    per_extra = r["extra_cost"] / r["extra"]

    # Per-unit outcomes, the same way the page computes them
    for u in units:
        w = u["series"][bw[0] : bw[1] + 1]
        u_noise = sd([b - a for a, b in zip(w, w[1:], strict=False)]) / 2**0.5
        exp = u["before"][PRIMARY] * r["ratio"]
        u["_lift"] = u["after"][PRIMARY] / exp - 1
        u["_out"] = (
            "gain"
            if u["after"][PRIMARY] > exp + u_noise
            else "loss"
            if u["after"][PRIMARY] < exp - u_noise
            else "noise"
        )
        u["_dcost"] = (u["after"]["cost"] / u["before"]["cost"]) / (
            r["ca"]["cost"] / r["cb"]["cost"]
        ) - 1
    gain = sum(u["_out"] == "gain" for u in T)
    loss = sum(u["_out"] == "loss" for u in T)
    cost_up = sum(u["_dcost"] > 0 for u in T)
    up_costlier = sum(u["_lift"] > 0 and u["_dcost"] > 0 for u in T)

    by_hood = []
    for h in p["neighborhoods"]:
        lst = [u for u in T if u["segment"] == h]
        by_hood.append((compare(lst, C)["lift"], hoods[h]["name"]))
    by_hood.sort(reverse=True)

    # Headline claims, asserted against the data
    lift_pct = round(r["lift"] * 100)
    assert r["lift"] > 0.1, "headline says trips rose against control"
    assert 4 < per_extra < 5, "headline cost per extra trip"
    assert gain > len(T) * 0.8 and loss == 0, "effects heading: most beat control, none fell short"
    assert cost_up == len(T), "effects heading: cost per trip rose at every pilot station"
    headline = (
        f"E-bikes lifted trips {lift_pct}% against control, at ${per_extra:.2f} for each extra trip"
    )
    assert len(headline.split()) <= 20 and ";" not in headline

    pilot_names = join(
        [
            hoods[h]["name"]
            for h in sorted(
                p["neighborhoods"], key=lambda h: [x["id"] for x in d["neighborhoods"]].index(h)
            )
        ]
    )
    dek = (
        f"{d['system']} put e-bikes at all {len(T)} stations in {pilot_names} from {nice(d['weeks'][p['start_week']])}. "
        f"The other {len(C)} stations are the control group, over the same before and after windows."
    )

    t_drop = 1 - r["ta"]["t"] / r["tb"]["t"]
    c_drop = 1 - r["ca"]["t"] / r["cb"]["t"]
    assert c_drop > t_drop > 0, "series heading: both fell, control more"
    rev = sum(s["revenue"] for s in d["stations"] if s["pilot"]) / sum(
        s["trips"] for s in d["stations"] if s["pilot"]
    )
    weekly_gap = r["extra_cost"] - r["extra"] * rev
    bridge = next(e for e in d["events"] if "bridge" in e["label"].lower())
    price = next(e for e in d["events"] if "price" in e["label"].lower())

    data = {
        "meta": {
            "title": headline,
            "dek": dek,
            "simulated": True,
            "source": f"{d['system']} station records",
            "period": f"{d['year']}, weekly",
            "limits": [
                "Dummy data for layout review. Not real. The stations, riders, events and every number here are made up.",
                f"Short windows: {bw[1] - bw[0] + 1} weeks before and {aw[1] - aw[0] + 1} after. One season does not show whether the lift lasts.",
                "Comparing against control takes out the shared seasonal swing, not a seasonal pattern that differs between neighborhoods.",
                "No randomization: the pilot neighborhoods were chosen, so any other change there from the start week would look like a pilot effect.",
                f"Events inside the windows: a price rise in the week of {nice(d['weeks'][price['week']])} for everyone, and a bridge closure from the week of {nice(d['weeks'][bridge['week']])} that cuts Riverside trips.",
                "Weekly noise is a per-week spread, so it overstates the uncertainty of a 13-week average.",
                "Longer rides are counted as better, which is a judgment.",
            ],
        },
        "nouns": {"unit": "station", "units": "stations"},
        "groups": {
            "treatment": {"name": "Pilot neighborhoods", "short": "Pilot"},
            "control": {"name": "Control neighborhoods", "short": "Control"},
        },
        "facets": {
            "segment": {"label": "Neighborhood", "all": "All neighborhoods"},
            "kind": {"label": "Station type", "all": "All types"},
        },
        "labels": {
            "segment": {h["id"]: h["name"] for h in d["neighborhoods"]},
            "kind": {slug(t): t for t in d["station_types"]},
        },
        "timeline": {
            "dates": d["weeks"],
            "step": "week",
            "before": bw,
            "after": aw,
            "start": p["start_week"],
            "events": [
                {"at": e["week"], "short": e["short"], "label": e["label"]} for e in d["events"]
            ],
        },
        "primary": {
            "id": PRIMARY,
            "name": "Trips",
            "noun": "trips",
            "per": "a week",
            "more": "more trips",
            "fewer": "fewer trips",
        },
        "measures": [{k: v for k, v in m.items() if k != "src"} for m in MEASURES],
        "units": [{k: v for k, v in u.items() if not k.startswith("_")} for u in units],
        "sections": {
            "series": {
                "title": f"Both groups fell after the spring peak, control by {c_drop * 100:.0f}% and the pilot by {t_drop * 100:.0f}%",
                "caption": "Weekly trips, indexed so the before window averages 100; hover for the week.",
            },
            "effects": {
                "title": f"{gain} of {len(T)} pilot stations beat control by more than their weekly noise, and cost per trip rose at every one",
                "caption": "One row per station: the dumbbell is trips before to after, the tick is control's change, the band is weekly noise.",
            },
            "scatter": {
                "title": (
                    f"All {len(T)}" if up_costlier == len(T) else f"{up_costlier} of {len(T)}"
                )
                + " pilot stations gained trips but got costlier per trip",
                "caption": "Up is more trips than control's trend predicts; right is a rise in the measure picked below.",
            },
            "groups": {
                "title": f"{by_hood[0][1]} gained the most at {by_hood[0][0] * 100:+.0f}%, {by_hood[-1][1]} the least at {by_hood[-1][0] * 100:+.0f}%",
                "caption": "One dot per pilot station, colored by outcome; click a group name to filter the page.",
            },
            "table": {
                "title": "Every station, before and after",
                "caption": "Muted numbers take out control's change.",
            },
        },
        "next": {
            "title": "Keep e-bikes in the pilot neighborhoods through the winter, but wait for a second window before expanding",
            "body": [
                f"The lift is large ({lift_pct}% against control, {r['extra']:,.0f} extra trips a week) and shows at {gain} of {len(T)} stations, but it comes from one window in neighborhoods that were picked.",
                f"Each extra trip costs ${per_extra:.2f} to run against about ${rev:.2f} of revenue per trip, so the pilot runs about ${weekly_gap:,.0f} a week short.",
            ],
        },
    }
    text = json.dumps(data, separators=(",", ":"))
    assert chr(0x2014) not in text
    OUT.write_text(text)
    print(f"wrote {OUT} ({len(text):,} bytes)")
    print("headline:", headline)
    print(
        f"check: lift {r['lift']:.4f}, extra trips {r['extra']:.0f}, extra cost {r['extra_cost']:.0f}, per extra {per_extra:.4f}"
    )


if __name__ == "__main__":
    main()
