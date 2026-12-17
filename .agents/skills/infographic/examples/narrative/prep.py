#!/usr/bin/env python3
# ruff: noqa: E501  (long lines here are page prose in strings; wrapping them hurts reading)
"""Shape the dummy example dataset for the narrative template.

Usage: python3 -I prep.py
Reads ../data/riverton.json (relative to this script), computes every number the page states and writes data.json
next to this script. Then build with:
    python3 ../../scripts/build.py --template narrative --data data.json --out narrative.html
"""

import json
import re
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "data" / "riverton.json"
OUT = HERE / "data.json"

d = json.loads(SRC.read_text())
S = d["stations"]
HOODS = {h["id"]: h for h in d["neighborhoods"]}
NW = len(d["weeks"])
YEAR = d["year"]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def fmt(n):
    return f"{round(n):,}"


def pct(x, digits=0):
    return f"{x * 100:.{digits}f}%"


def signed_pct(x):
    v = round(x * 100)
    return ("−" if v < 0 else "+") + f"{abs(v)}%"


def day(iso):
    dt = date.fromisoformat(iso)
    return f"{dt.strftime('%B')} {dt.day}"


def hour_label(h):
    return "midnight" if h == 0 else "noon" if h == 12 else f"{h % 12} {'am' if h < 12 else 'pm'}"


def join(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# ---------------------------------------------------------------- totals and neighborhood shares
total = sum(s["trips"] for s in S)
assert total == sum(sum(s["weekly_trips"]) for s in S)
n_st = len(S)
hood_tot = {h: sum(s["trips"] for s in S if s["hood"] == h) for h in HOODS}
hood_n = {h: sum(1 for s in S if s["hood"] == h) for h in HOODS}
hood_rank = sorted(HOODS, key=lambda h: -hood_tot[h])
top2 = hood_rank[:2]
top2_share = sum(hood_tot[h] for h in top2) / total
top2_n = sum(hood_n[h] for h in top2)
assert top2_share > 0.5, "the first section heading says more than half"
low = hood_rank[-1]
hn = lambda h: HOODS[h]["name"]  # noqa: E731

# ---------------------------------------------------------------- station types
types = d["station_types"]
TID = {t: slug(t) for t in types}
type_tot = {t: sum(s["trips"] for s in S if s["type"] == t) for t in types}
type_n = {t: sum(1 for s in S if s["type"] == t) for t in types}
top_type = max(types, key=lambda t: type_tot[t])
top_share = type_tot[top_type] / total
top_station_share = type_n[top_type] / n_st
assert top_share > top_station_share * 1.4, "the second section says hubs punch above their number"
q_n = n_st // 4
by_trips = sorted(S, key=lambda s: -s["trips"])
rank = {s["id"]: i + 1 for i, s in enumerate(by_trips)}
q_share = sum(s["trips"] for s in by_trips[:q_n]) / total
q_top_type = sum(1 for s in by_trips[:q_n] if s["type"] == top_type)
per_station = {t: type_tot[t] / type_n[t] for t in types}
low_type = min(types, key=lambda t: per_station[t])
hub_x = per_station[top_type] / per_station[low_type]
new_st = [s for s in S if s["opened"] == YEAR]
new_hoods = sorted({s["hood"] for s in new_st}, key=hood_rank.index)

# ---------------------------------------------------------------- weekly series
week_tot = [sum(s["weekly_trips"][i] for s in S) for i in range(NW)]
winter_avg = sum(week_tot[0:13]) / 13
spring_peak = max(range(13, 27), key=lambda i: week_tot[i])
summer_low = min(range(27, 40), key=lambda i: week_tot[i])
year_peak = max(range(NW), key=lambda i: week_tot[i])
assert (
    week_tot[summer_low] < week_tot[spring_peak] and week_tot[summer_low] < week_tot[year_peak]
), "two peaks and a summer slump"

# ---------------------------------------------------------------- pilot comparison
P = d["pilot"]
pilot_hoods = set(P["neighborhoods"])
b0, b1 = P["before_weeks"]
a0, a1 = P["after_weeks"]


def window(pred, a, b):
    return sum(sum(s["weekly_trips"][a : b + 1]) for s in S if pred(s))


pil_b, pil_a = (
    window(lambda s: s["hood"] in pilot_hoods, b0, b1),
    window(lambda s: s["hood"] in pilot_hoods, a0, a1),
)
ctl_b, ctl_a = (
    window(lambda s: s["hood"] not in pilot_hoods, b0, b1),
    window(lambda s: s["hood"] not in pilot_hoods, a0, a1),
)
pil_chg, ctl_chg = pil_a / pil_b - 1, ctl_a / ctl_b - 1
rel = (1 + pil_chg) / (1 + ctl_chg) - 1
assert pil_chg < 0 and ctl_chg < 0 and rel > 0, (
    "headline wording assumes both fell and the pilot areas fell less"
)
pil_names = join(hn(h) for h in sorted(pilot_hoods, key=hood_rank.index))

# ---------------------------------------------------------------- events; rebuild the expansion label from the records
events = []
for e in d["events"]:
    label = e["label"]
    if e["short"] == "Expansion":
        label = f"{len(new_st)} new stations open in {join(hn(h) for h in new_hoods)}"
    events.append({"index": e["week"], "short": e["short"], "label": label})
ev = {e["short"]: e for e in d["events"]}
riv = [sum(s["weekly_trips"][i] for s in S if s["hood"] == "riverside") for i in range(NW)]
bw = ev["Bridge closed"]["week"]
riv_dip = (sum(riv[bw : bw + 4]) / 4) / (sum(riv[bw - 4 : bw]) / 4) - 1
camp = [sum(s["weekly_trips"][i] for s in S if s["type"] == "Campus") for i in range(NW)]
camp_dip = (sum(camp[21:23]) / 2) / (sum(camp[19:21]) / 2) - 1
assert riv_dip < -0.1 and camp_dip < -0.2, "the line section names both dips"

# ---------------------------------------------------------------- hourly profiles
hourly = d["hourly_share_by_type"]
peak = {t: max(range(24), key=lambda i: hourly[t][i]) for t in types}
PLURAL = {
    "Transit hub": "transit hubs",
    "Office block": "office blocks",
    "Residential street": "residential streets",
    "Park or waterfront": "parks and the waterfront",
    "Campus": "campus stations",
}
by_hour = {}
for t in types:
    by_hour.setdefault(peak[t], []).append(PLURAL.get(t, t.lower()))
order = sorted(by_hour, key=lambda h: (-len(by_hour[h]), h))
parts = [
    f"{join(by_hour[h])} {'peak at ' if i == 0 else 'at '}{hour_label(h)}"
    for i, h in enumerate(order)
]
hour_heading = ", ".join(parts)
hour_heading = hour_heading[0].upper() + hour_heading[1:]
spread_type = min(types, key=lambda t: hourly[t][peak[t]])
assert hourly[top_type][peak[top_type]] > hourly[spread_type][peak[spread_type]]

# ---------------------------------------------------------------- ranked table facts
busiest, quietest = by_trips[0], by_trips[-1]
ratio = busiest["trips"] / quietest["trips"]

# ---------------------------------------------------------------- items
items = []
for s in S:
    pb, pa = s["pilot_before"], s["pilot_after"]
    items.append(
        {
            "id": s["id"],
            "name": s["name"],
            "group": s["hood"],
            "category": TID[s["type"]],
            "value": s["trips"],
            "detail": f"{s['docks']} docks, opened {s['opened']}",
            "series": s["weekly_trips"],
            "flags": {"top": rank[s["id"]] <= q_n, "new": s["opened"] == YEAR, "pilot": s["pilot"]},
            "metrics": {
                "avg_minutes": s["avg_minutes"],
                "empty": s["empty_pct"] / 100,
                "full": s["full_pct"] / 100,
                "rebalance": s["rebalance_visits"],
                "revenue": s["revenue"],
                "cost": s["cost"],
                "cpt": round(s["cost"] / s["trips"], 4),
                "cpt_change": round(pa["cost_per_trip"] - pb["cost_per_trip"], 4),
                "rating": s["rating"],
            },
            "compare": {
                "per_week": [pb["trips_per_week"], pa["trips_per_week"]],
                "minutes": [pb["avg_minutes"], pa["avg_minutes"]],
                "empty": [pb["empty_pct"] / 100, pa["empty_pct"] / 100],
                "cpt": [pb["cost_per_trip"], pa["cost_per_trip"]],
            },
        }
    )

winn = b1 - b0 + 1
before_txt = f"{day(d['weeks'][b0])} to {day(d['weeks'][b1])}"
after_txt = f"{day(d['weeks'][a0])} to {day(d['weeks'][a1])}"
title = f"Two neighborhoods start {pct(top2_share)} of bike trips, and e-bike areas held up {pct(rel)} better in summer"
assert len(title.split()) <= 20 and ";" not in title

data = {
    "meta": {
        "title": title,
        "dek": (
            f"{d['system']} logged {fmt(total)} trips from {n_st} stations in {YEAR}. "
            f"The {type_n[top_type]} {PLURAL[top_type]}, a quarter of the network, started {pct(top_share)} of them. "
            "Where e-bikes arrived in July, riding held up through a summer slump that hit the rest of the city harder."
        ),
        "simulated": True,
        "source": f"{d['system']} trip records",
        "period": str(YEAR),
        "tiles": [
            {
                "value": fmt(total),
                "label": f"Trips in {YEAR}",
                "detail": f"About {fmt(total / NW)} a week across all {n_st} stations",
            },
            {
                "value": pct(top2_share),
                "label": f"Start in {hn(top2[0])} and {hn(top2[1])}",
                "detail": f"Which hold {top2_n} of the {n_st} stations",
            },
            {
                "value": pct(top_share),
                "label": f"Start at the {type_n[top_type]} {PLURAL[top_type]}",
                "detail": f"Which are {pct(top_station_share)} of stations",
            },
            {
                "value": signed_pct(pil_chg),
                "label": "Pilot-area trips, spring to summer",
                "detail": f"Against {signed_pct(ctl_chg)} in the other neighborhoods",
            },
        ],
        "method": [
            f"Trips are counted at the station where they start. Neighborhood and type totals add up each station's {YEAR} trips.",
            f"The busiest quarter is the {q_n} stations with the most trips.",
            f"The pilot comparison sums trips in the {winn} weeks before the pilot ({before_txt}) and the {winn} weeks after ({after_txt}), for the pilot neighborhoods and for the rest. The relative figure is the ratio of the two changes.",
            "Hourly profiles are the share of a typical weekday's trips that start in each hour, for each station type.",
        ],
        "limits": [
            "This is dummy data made for layout review. None of it describes a real city or a real bike-share system.",
            "The pilot was not randomized. The other neighborhoods differ in density and mix, so part of the gap may come from who lives there.",
            "Counts are complete for the year, so the charts show no sampling band. Week-to-week swings of a few percent are normal and are not marked.",
            "Rider ratings are judgments from riders who chose to rate. They sit next to the measured figures and are not blended into them.",
        ],
    },
    "names": {
        "item": "station",
        "items": "stations",
        "group": "neighborhood",
        "groups": "neighborhoods",
        "category": "station type",
        "categories": "station types",
        "measure": "trips",
    },
    "labels": {"group": {h: hn(h) for h in hood_rank}, "category": {TID[t]: t for t in types}},
    "groupInfo": {
        h: dict(
            {"detail": HOODS[h]["kind"]}, **({"tag": "e-bike pilot"} if HOODS[h]["pilot"] else {})
        )
        for h in hood_rank
    },
    "measure": {"label": "Trips", "format": "int"},
    "series": {
        "label": "Trips each week",
        "step": "week",
        "dates": d["weeks"],
        "events": events,
        "windows": [
            {"from": b0, "to": b1, "label": "Before the pilot", "short": "Before"},
            {"from": a0, "to": a1, "label": "After the pilot", "short": "After"},
        ],
    },
    "items": items,
    "record": {
        "fields": [
            {"key": "avg_minutes", "label": "Average ride, minutes", "format": "dec1"},
            {"key": "empty", "label": "Hours with no bike to take", "format": "pct1"},
            {"key": "full", "label": "Hours with no free dock", "format": "pct1"},
            {"key": "rebalance", "label": "Truck rebalancing visits", "format": "int"},
            {"key": "revenue", "label": "Revenue", "format": "money"},
            {"key": "cost", "label": "Operating cost", "format": "money"},
            {"key": "cpt", "label": "Cost per trip", "format": "money2"},
            {"key": "rating", "label": "Rider rating, 1 to 5", "format": "dec2", "judged": True},
        ],
        "compare": {
            "title": "Spring window against summer window",
            "before": "Spring",
            "after": "Summer",
            "fields": [
                {"key": "per_week", "label": "Trips a week", "format": "int", "change": "pct"},
                {
                    "key": "minutes",
                    "label": "Average ride, minutes",
                    "format": "dec1",
                    "change": "diff",
                },
                {
                    "key": "empty",
                    "label": "No bikes, share of hours",
                    "format": "pct1",
                    "change": "diff",
                },
                {"key": "cpt", "label": "Cost per trip", "format": "money2", "change": "diff"},
            ],
        },
    },
    "sections": [
        {
            "kicker": "Question 1 · Where do trips start?",
            "heading": "Two neighborhoods start more than half of all trips",
            "text": [
                f"{hn(top2[0])} ({pct(hood_tot[top2[0]] / total)}) and {hn(top2[1])} ({pct(hood_tot[top2[1]] / total)}) together start {pct(top2_share)} of the year's trips, from {top2_n} of the {n_st} stations. At the other end, the {hood_n[low]} stations in {hn(low)} start {fmt(hood_tot[low])} trips, {pct(hood_tot[low] / total, 1)} of the total.",
                "Pick a neighborhood in the bar, or in the selector further down, and the station grid, the weekly chart and the table all narrow to it.",
            ],
            "kind": "share",
            "chart": {
                "title": f"Every trip in {YEAR}, by the neighborhood where it started",
                "caption": f"Width is each neighborhood's share of the {fmt(total)} trips. Click a neighborhood to list its stations below and filter every chart on the page.",
            },
        },
        {
            "kicker": "Question 2 · Which stations do the work?",
            "heading": f"{type_n[top_type]} {PLURAL[top_type]} start {pct(top_share)} of trips",
            "text": [
                f"{PLURAL[top_type].capitalize()} are {pct(top_station_share)} of the stations. Each started about {fmt(per_station[top_type])} trips over the year, {hub_x:.1f} times the {fmt(per_station[low_type])} at a typical {low_type.lower()} station. {q_top_type} of the {q_n} busiest stations are {PLURAL[top_type]}, and that busiest quarter starts {pct(q_share)} of all trips.",
                f"The {len(new_st)} stations that opened in {YEAR}, in {join(hn(h) for h in new_hoods)}, started {fmt(sum(s['trips'] for s in new_st))} trips between them.",
            ],
            "kind": "waffle",
            "chart": {
                "title": "Every station, one square, grouped by type",
                "caption": "Squares are sorted by trips, most first. Switch what the fill shows; hover for the numbers, click a square for the station's record, click a type name to filter by it.",
                "modes": [
                    {
                        "flag": "top",
                        "label": "Busiest quarter",
                        "yes": "Busiest quarter by trips",
                        "no": "The other stations",
                    },
                    {
                        "flag": "new",
                        "label": f"Opened in {YEAR}",
                        "yes": f"Opened in {YEAR}",
                        "no": "Opened earlier",
                    },
                    {
                        "flag": "pilot",
                        "label": "In the e-bike pilot",
                        "yes": "In an e-bike pilot neighborhood",
                        "no": "Not in the pilot",
                    },
                ],
            },
        },
        {
            "kicker": "Question 3 · How did the year change?",
            "heading": "Riding peaked in spring and fall, and the e-bike areas skipped most of the summer slump",
            "text": [
                f"Weekly trips rose from about {fmt(round(winter_avg, -2))} in winter to {fmt(week_tot[spring_peak])} in the week of {day(d['weeks'][spring_peak])}, sagged to {fmt(week_tot[summer_low])} by {day(d['weeks'][summer_low])}, and reached the year's high of {fmt(week_tot[year_peak])} in the week of {day(d['weeks'][year_peak])}.",
                f"Riverside lost {pct(-riv_dip)} of its weekly trips in the four weeks the Ferry Street bridge was closed from {day(d['weeks'][bw])}. Campus stations dipped {pct(-camp_dip)} in the two weeks from {day(d['weeks'][21])}.",
            ],
            "kind": "line",
            "chart": {
                "title": "Trips each week",
                "caption": f"Hover for the week's count. The brackets under the axis mark the {winn}-week windows used to compare the pilot.",
            },
            "second": {
                "text": [
                    f"E-bikes arrived in {pil_names} on {day(d['weeks'][P['start_week']])}. Comparing the {winn} weeks after ({after_txt}) with the {winn} weeks before ({before_txt}), trips there changed {signed_pct(pil_chg)}, against {signed_pct(ctl_chg)} in the other neighborhoods over the same weeks.",
                    f"Both windows carry the same seasonal slide, so the fair reading is the gap, not either number alone: **pilot areas held up about {pct(rel)} better than the rest.** That is a reading of a comparison, not a controlled test.",
                ],
                "kind": "change",
                "chart": {
                    "title": "Change in trips from the spring window to the summer window",
                    "caption": "Both groups first, then each neighborhood. Click a neighborhood to filter the page to it.",
                    "sets": [
                        {
                            "name": "Pilot neighborhoods",
                            "groups": sorted(pilot_hoods, key=hood_rank.index),
                        },
                        {
                            "name": "Other neighborhoods",
                            "groups": [h for h in hood_rank if h not in pilot_hoods],
                        },
                    ],
                },
            },
        },
        {
            "kicker": "Question 4 · When in the day do people ride?",
            "heading": hour_heading,
            "text": [
                f"{PLURAL[top_type].capitalize()} take {pct(hourly[top_type][peak[top_type]])} of their weekday trips in the hour from {hour_label(peak[top_type])}, the sharpest peak in the network. {PLURAL[spread_type].capitalize()} spread their riding more evenly: their busiest hour holds {pct(hourly[spread_type][peak[spread_type]])}."
            ],
            "kind": "multiples",
            "chart": {
                "title": "Share of a weekday's trips in each hour, by station type",
                "caption": "All panels use the same scale. Hover to compare one hour across every type; click a panel to filter the page to that type.",
                "profiles": {TID[t]: hourly[t] for t in types},
                "x": [("12 am" if h == 0 else hour_label(h)) for h in range(24)],
                "xTitle": "Hour starting",
                "ticks": [
                    {"index": 6, "label": "6 am"},
                    {"index": 12, "label": "noon"},
                    {"index": 18, "label": "6 pm"},
                ],
                "format": "pct1",
            },
        },
        {
            "kicker": "Question 5 · Which stations stand out?",
            "heading": f"The busiest station starts {round(ratio)} times as many trips as the quietest",
            "text": [
                f"{busiest['name']} in {hn(busiest['hood'])} started {fmt(busiest['trips'])} trips, and {quietest['name']} in {hn(quietest['hood'])} started {fmt(quietest['trips'])}. The table gives trips, empty-dock hours and cost per trip the same width, so a busy station that often runs dry, or one that is costly to run, is as easy to spot as a busy one."
            ],
            "kind": "ranked",
            "chart": {
                "title": "Stations ranked by trips",
                "caption": "No bikes: share of hours with no bike to take (lower is better). Cost per trip: operating cost over trips; the muted figure is the change from the spring window to the summer window. Rating is riders' own 1 to 5 score, a judgment rather than a measurement. Click a header to sort, a row for the full record.",
                "columns": [
                    {"key": "value", "label": "Trips", "format": "int", "bar": True},
                    {"key": "empty", "label": "No bikes", "format": "pct1", "bar": True},
                    {
                        "key": "cpt",
                        "label": "Cost per trip",
                        "format": "money2",
                        "bar": True,
                        "delta": "cpt_change",
                    },
                    {"key": "rating", "label": "Rating", "format": "dec1", "judged": True},
                ],
            },
        },
    ],
}

OUT.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
print(f"wrote {OUT}")
print("headline:", title)
print("hours:", hour_heading)
