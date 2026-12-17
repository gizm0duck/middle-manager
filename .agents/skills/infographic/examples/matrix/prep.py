#!/usr/bin/env python3
# ruff: noqa: E501  (long lines here are page prose in strings; wrapping them hurts reading)
"""Shape the example dataset for the matrix template.

Reads ../data/riverton.json (relative to this script), computes every number the page states, asserts each
headline claim, and writes data.json beside this script. Build the page with:

    python3 ../../scripts/build.py --template matrix --data data.json --out matrix.html
"""

import json
import statistics
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "data" / "riverton.json"
OUT = HERE / "data.json"


def main():
    d = json.loads(SRC.read_text())
    stations = d["stations"]
    hoods = {h["id"]: h for h in d["neighborhoods"]}
    types = d["station_types"]
    type_id = {t: t.lower().replace(" ", "-") for t in types}

    for s in stations:
        s["cpt"] = s["cost"] / s["trips"]
        s["rpd"] = s["revenue"] / s["docks"]

    total_trips = sum(s["trips"] for s in stations)
    net_cpt = sum(s["cost"] for s in stations) / total_trips
    by_trips = sorted(stations, key=lambda s: -s["trips"])
    top, rest = by_trips[:10], by_trips[10:]
    top_share = sum(s["trips"] for s in top) / total_trips
    top_rating = statistics.mean(s["rating"] for s in top)
    rest_rating = statistics.mean(s["rating"] for s in rest)
    top_empty = statistics.mean(s["empty_pct"] for s in top)
    rest_empty = statistics.mean(s["empty_pct"] for s in rest)
    busiest = by_trips[0]

    def hood_of(hid):
        return [s for s in stations if s["hood"] == hid]

    hstats = {}
    for hid in hoods:
        ss = hood_of(hid)
        trips = sum(s["trips"] for s in ss)
        hstats[hid] = {
            "trips": trips,
            "cpt": sum(s["cost"] for s in ss) / trips,
            "rating": statistics.mean(s["rating"] for s in ss),
        }
    quiet = min(hstats, key=lambda h: hstats[h]["trips"])
    best_rated = max(hstats, key=lambda h: hstats[h]["rating"])
    worst_rated = min(hstats, key=lambda h: hstats[h]["rating"])
    dearest_hood = max(hstats, key=lambda h: hstats[h]["cpt"])
    cheapest_hood = min(hstats, key=lambda h: hstats[h]["cpt"])

    # Headline claims, checked against the data.
    assert top_rating < rest_rating, "the busiest stations should rate below the rest"
    assert top_empty > rest_empty, "the busiest stations should sit empty more often"
    assert 0.3 < top_share < 0.4
    headline = (
        f"The 10 busiest stations carry {top_share:.0%} of trips "
        f"but rate {top_rating:.2f} of 5, against {rest_rating:.2f} at the rest"
    )
    assert len(headline.split()) <= 20 and ";" not in headline

    dek = (
        f"Each row is one of the network's {len(stations)} stations and each column one measure, all at the "
        "same width. The stations riders use most are the ones that most often run out of bikes. Quiet outer "
        "stations are well liked but costly to keep stocked. Click a neighborhood to pick it out everywhere, "
        "or any row to open that station's record."
    )

    tiles = [
        {
            "value": f"{top_share:.0%}",
            "label": "Trips at the 10 busiest",
            "detail": f"of the year's {total_trips:,} trips start at the 10 busiest stations",
        },
        {
            "value": f"{top_rating:.2f}",
            "label": "Their rating",
            "detail": f"average rider rating at those 10, against {rest_rating:.2f} at the other {len(rest)}",
        },
        {
            "value": f"{top_empty:.0f}%",
            "label": "Their empty hours",
            "detail": f"of hours the 10 busiest sit empty, against {rest_empty:.0f}% for the rest",
        },
        {
            "value": f"${net_cpt:.2f}",
            "label": "Cost per trip",
            "detail": f"across the network; {hoods[quiet]['name']} pays ${hstats[quiet]['cpt']:.2f}",
        },
        {
            "value": f"{busiest['trips']:,}",
            "label": "Busiest station",
            "detail": f"trips at {busiest['name']} ({hoods[busiest['hood']]['name']})",
        },
    ]

    metrics = [
        {
            "key": "trips",
            "label": "Trips",
            "name": "Trips a year",
            "unit": "a year",
            "phrase": "trips",
            "better": "higher",
            "kind": "measured",
            "in_blend": True,
            "aggregate": "sum",
            "format": {"style": "integer"},
        },
        {
            "key": "empty",
            "label": "Empty",
            "name": "Empty-dock hours",
            "unit": "% hours",
            "phrase": "empty-dock hours",
            "better": "lower",
            "kind": "measured",
            "in_blend": True,
            "format": {"style": "percent", "dp": 1},
        },
        {
            "key": "full",
            "label": "Full",
            "name": "Full-dock hours",
            "unit": "% hours",
            "phrase": "full-dock hours",
            "better": "lower",
            "kind": "measured",
            "in_blend": True,
            "format": {"style": "percent", "dp": 1},
        },
        {
            "key": "ride",
            "label": "Ride",
            "name": "Average ride",
            "unit": "minutes",
            "phrase": "ride length",
            "better": "neither",
            "kind": "measured",
            "in_blend": False,
            "format": {"style": "decimal", "dp": 1},
        },
        {
            "key": "cost",
            "label": "Cost",
            "name": "Cost per trip",
            "unit": "per trip",
            "phrase": "cost per trip",
            "better": "lower",
            "kind": "measured",
            "in_blend": True,
            "format": {"style": "money", "dp": 2},
            "chip_suffix": "a trip",
        },
        {
            "key": "revenue",
            "label": "Revenue",
            "name": "Revenue per dock",
            "unit": "per dock",
            "phrase": "revenue per dock",
            "better": "higher",
            "kind": "measured",
            "in_blend": True,
            "format": {"style": "money", "dp": 0},
        },
        {
            "key": "rating",
            "label": "Rating",
            "name": "Rider rating",
            "unit": "1 to 5",
            "phrase": "rider rating",
            "better": "higher",
            "kind": "judged",
            "judged_by": "rated by riders",
            "in_blend": True,
            "format": {"style": "decimal", "dp": 2},
            "chip_suffix": "rating",
        },
    ]

    views = [
        {"id": "rating", "label": "Score", "metrics": ["rating"]},
        {"id": "trips", "label": "Volume", "metrics": ["trips"]},
        {
            "id": "reliability",
            "label": "Reliability",
            "name": "Empty plus full hours",
            "head": "Empty + full",
            "metrics": ["empty", "full"],
            "combine": "sum",
        },
        {"id": "cost", "label": "Cost", "metrics": ["cost"]},
        {"id": "blend", "label": "Blended"},
    ]

    entities = []
    for s in stations:
        entities.append(
            {
                "id": s["id"],
                "name": s["name"],
                "group": s["hood"],
                "category": type_id[s["type"]],
                "note": f"{s['docks']} docks · opened {s['opened']}"
                + (" · e-bike pilot" if s["pilot"] else ""),
                "values": {
                    "trips": s["trips"],
                    "rating": s["rating"],
                    "empty": s["empty_pct"],
                    "full": s["full_pct"],
                    "ride": s["avg_minutes"],
                    "cost": round(s["cpt"], 4),
                    "revenue": round(s["rpd"], 2),
                },
                "series": s["weekly_trips"],
            }
        )

    # Blended score, computed the way the template does: each blended metric rescaled 0 (worst) to 1 (best).
    blend_keys = [m for m in metrics if m["in_blend"]]
    rng = {
        m["key"]: (
            min(e["values"][m["key"]] for e in entities),
            max(e["values"][m["key"]] for e in entities),
        )
        for m in blend_keys
    }

    def norm(m, v):
        lo, hi = rng[m["key"]]
        t = (v - lo) / (hi - lo) if hi > lo else 1
        return 1 - t if m["better"] == "lower" else t

    blend = {
        e["id"]: statistics.mean(norm(m, e["values"][m["key"]]) for m in blend_keys)
        for e in entities
    }
    busiest_rank = 1 + sum(1 for v in blend.values() if v > blend[busiest["id"]])
    assert busiest_rank > len(stations) / 3, (
        "the busiest station should sit outside the top third on the blend"
    )

    def ordn(n):
        return (
            f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"
        )

    grid_title = (
        f"The busiest station, {busiest['name']}, ranks only {ordn(busiest_rank)} of "
        f"{len(stations)} once every measure counts"
    )

    groups = [{"id": hid, "values": {"cost": round(hstats[hid]["cpt"], 4)}} for hid in hoods]

    # Grid annotations: the station empty most often and the costliest trip.
    most_empty = max(stations, key=lambda s: s["empty_pct"])
    dearest = max(stations, key=lambda s: s["cpt"])
    extra = []
    if most_empty["trips"] == max(s["trips"] for s in stations):
        extra.append(f"the most trips ({most_empty['trips']:,})")
    if most_empty["rating"] == min(s["rating"] for s in stations):
        extra.append(f"the lowest rating ({most_empty['rating']:.2f})")
    annotations = [
        {
            "entity": most_empty["id"],
            "metric": "empty",
            "text": f"Most empty hours: no bike {most_empty['empty_pct']:.0f}% of the time",
            "detail": ("It also has " + " and ".join(extra))
            if extra
            else hoods[most_empty["hood"]]["name"],
        },
        {
            "entity": dearest["id"],
            "metric": "cost",
            "text": f"Costliest trip: ${dearest['cpt']:.2f}, {dearest['cpt'] / net_cpt:.1f} times the network's ${net_cpt:.2f}",
            "detail": f"{dearest['trips']:,} trips a year carry ${dearest['cost']:,} of running cost",
        },
    ]

    # Panel findings.
    spread = max(
        hoods,
        key=lambda h: max(s["rating"] for s in hood_of(h)) - min(s["rating"] for s in hood_of(h)),
    )
    sp = [s["rating"] for s in hood_of(spread)]
    type_avg = {t: statistics.mean(s["trips"] for s in stations if s["type"] == t) for t in types}
    hub, res = type_avg["Transit hub"], type_avg["Residential street"]
    assert hub == max(type_avg.values())
    empty_n = sum(1 for s in stations if s["empty_pct"] > 10)
    full_n = sum(1 for s in stations if s["full_pct"] > 10)
    assert empty_n > full_n
    panels = [
        {
            "type": "group-dots",
            "metric": "rating",
            "title": "Average rating by neighborhood",
            "caption": (
                f"{hoods[best_rated]['name']} rates highest ({hstats[best_rated]['rating']:.2f}) and "
                f"{hoods[worst_rated]['name']} lowest ({hstats[worst_rated]['rating']:.2f}); "
                f"{hoods[spread]['name']}'s stations run from {min(sp):.2f} to {max(sp):.2f}."
            ),
            "note": "Dots: each station. Tick: the neighborhood average.",
        },
        {
            "type": "group-bars",
            "metric": "cost",
            "title": "Cost per trip by neighborhood",
            "caption": (
                f"{hoods[dearest_hood]['name']} pays ${hstats[dearest_hood]['cpt']:.2f} a trip, "
                f"{hstats[dearest_hood]['cpt'] / hstats[cheapest_hood]['cpt']:.1f} times "
                f"{hoods[cheapest_hood]['name']}'s ${hstats[cheapest_hood]['cpt']:.2f}, with "
                f"{hstats[dearest_hood]['trips']:,} trips a year against {hstats[cheapest_hood]['trips']:,}."
            ),
            "note": "Bar: the neighborhood's total cost over its total trips. Thin line: range across its stations.",
        },
        {
            "type": "category-bars",
            "metric": "trips",
            "title": "Trips by station type",
            "caption": f"Transit hubs average {hub:,.0f} trips a station, {hub / res:.1f} times a residential street ({res:,.0f}).",
            "note": "Bars: average yearly trips per station of that type, all 60 stations.",
        },
        {
            "type": "scatter",
            "x": "empty",
            "y": "full",
            "title": "Empty against full hours",
            "caption": (
                f"Running out of bikes is the bigger problem: {empty_n} stations are empty more than 10% of "
                f"hours, but only {full_n} are full that often."
            ),
            "x_title": "share of hours empty",
            "y_title": "share of hours full",
            "annotate": {
                "entity": most_empty["id"],
                "text": most_empty["name"],
                "detail": f"empty {most_empty['empty_pct']:.0f}% of hours",
            },
        },
    ]

    weeks = [date.fromisoformat(w) for w in d["weeks"]]
    week_labels = [f"Week of {w.strftime('%b')} {w.day}" for w in weeks]
    ticks, seen = [], set()
    for i, w in enumerate(weeks):
        if w.month in (1, 4, 7, 10) and w.month not in seen:
            seen.add(w.month)
            ticks.append({"index": i, "label": w.strftime("%b")})
    bridge = next(e for e in d["events"] if "bridge" in e["label"].lower())
    series = {
        "title": "Weekly trips, {value} for the year",
        "metric": "trips",
        "unit": "trips",
        "caption": (
            "Line: this station. Gray band: the middle half of all 60 stations that week. "
            "Numbers mark events; the shaded weeks are the bridge closure."
        ),
        "labels": week_labels,
        "ticks": ticks,
        "events": [{"index": e["week"], "label": e["label"]} for e in d["events"]],
        "spans": [{"start": bridge["week"], "end": bridge["week"] + 3, "label": "Bridge closed"}],
    }

    out = {
        "meta": {
            "title": headline,
            "dek": dek,
            "simulated": True,
            "kicker": f"{d['system']} station scorecard, {d['year']}",
            "source": f"{d['system']} station records (generated dummy data)",
            "period": f"calendar year {d['year']}",
            "tiles": tiles,
            "limits": [
                "This is dummy data generated for layout review, not real stations or riders.",
                "Cost per trip divides a station's yearly cost by its trips, so stations that opened in 2026, "
                "with no trips before April, look costlier than they will in a full year.",
                "Ratings carry no count of raters, so differences under about 0.1 should not be read as real.",
            ],
        },
        "noun": {"one": "station", "many": "stations"},
        "group_noun": {"one": "neighborhood", "many": "neighborhoods"},
        "category_noun": {"one": "station type", "many": "station types"},
        "labels": {
            "group": {h: hoods[h]["name"] for h in hoods},
            "category": {type_id[t]: t for t in types},
        },
        "metrics": metrics,
        "views": views,
        "default_view": "blend",
        "selected": busiest["id"],
        "groups": groups,
        "entities": entities,
        "chips": {"metrics": ["rating", "cost"]},
        "status_total": {"metric": "trips", "label": "trips"},
        "grid": {"title": grid_title},
        "annotations": annotations,
        "panels": panels,
        "series": series,
    }
    OUT.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {OUT}")
    print(headline)


if __name__ == "__main__":
    main()
