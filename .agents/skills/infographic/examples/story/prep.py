#!/usr/bin/env python3
# ruff: noqa: E501  (long lines here are page prose in strings; wrapping them hurts reading)
"""Shape the example dataset for the story template.

Usage: python3 -I prep.py
Reads ../data/riverton.json (relative to this script), computes every number the page shows in words, checks each
claim the headline, dek, tiles and step cards make, and writes data.json next to this script. The template draws the
charts from the per-item values written here, so the words and the charts come from the same numbers.
"""

import json
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "data" / "riverton.json"
OUT = HERE / "data.json"
MINUS = "−"

d = json.loads(SRC.read_text())
S = d["stations"]
HOODS = {h["id"]: h for h in d["neighborhoods"]}
WEEKS = d["weeks"]
NW = len(WEEKS)
YEAR = d["year"]
P = d["pilot"]
EV = {e["short"]: e for e in d["events"]}


def fmt(n):
    return f"{round(n):,}"


def pct(x):
    return f"{round(x * 100)}%"


def spct(x):
    v = round(x * 100)
    return (MINUS if v < 0 else "+") + f"{abs(v)}%"


def money2(x):
    return f"${x:.2f}"


def day(i):
    dt = date.fromisoformat(WEEKS[i])
    return f"{dt.strftime('%B')} {dt.day}"


def month(i):
    return date.fromisoformat(WEEKS[i]).strftime("%B")


def join(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def word(n):
    if n >= 21:
        return str(n)
    return [
        "zero",
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
        "seven",
        "eight",
        "nine",
        "ten",
        "eleven",
        "twelve",
        "thirteen",
        "fourteen",
        "fifteen",
        "sixteen",
        "seventeen",
        "eighteen",
        "nineteen",
        "twenty",
    ][n]


def wavg(s, w):
    return sum(s["weekly_trips"][w[0] : w[1] + 1]) / (w[1] - w[0] + 1)


def change(s, a, b):
    base = wavg(s, a)
    return None if base == 0 else wavg(s, b) / base - 1


def group_change(stations, a, b):
    """Change in average weekly trips for a group, adding the stations up first."""
    return sum(wavg(s, b) for s in stations) / sum(wavg(s, a) for s in stations) - 1


def hname(h):
    return HOODS[h]["name"]


# ---------------------------------------------------------------- windows (inclusive week indexes)
bridge_w = EV["Bridge closed"]["week"]
expansion_w = EV["Expansion"]["week"]
WIN = {
    "winter": [0, expansion_w - 2],
    "spring": list(P["before_weeks"]),
    "summer": list(P["after_weeks"]),
    "fall": [P["after_weeks"][1] + 1, NW - 1],
    "bridgeBefore": [bridge_w - 4, bridge_w - 1],
    "bridgeDuring": [bridge_w, bridge_w + 3],
    "openRun": [expansion_w, NW - 1],
}
assert WIN["winter"][1] < WIN["spring"][0] and WIN["spring"][1] < WIN["summer"][0] < WIN["fall"][0]
assert "4 weeks" in EV["Bridge closed"]["label"], (
    "the cards say the bridge was closed for four weeks"
)

# ---------------------------------------------------------------- per-station measures
new = [s for s in S if s["opened"] == YEAR]
old = [s for s in S if s["opened"] < YEAR]
for s in new:
    assert sum(s["weekly_trips"][:expansion_w]) == 0 and s["weekly_trips"][expansion_w] > 0
pil = [s for s in S if s["hood"] in P["neighborhoods"]]
ctl = [s for s in S if s["hood"] not in P["neighborhoods"]]
assert all(s["pilot"] == (s["hood"] in P["neighborhoods"]) for s in S)

V = {}
for s in S:
    V[s["id"]] = {
        "trips": s["trips"],
        "spring": None if s in new else change(s, WIN["winter"], WIN["spring"]),
        "run": wavg(s, WIN["openRun"]),
        "summer": change(s, WIN["spring"], WIN["summer"]),
        "bridge": change(s, WIN["bridgeBefore"], WIN["bridgeDuring"]),
        "fall": None if s in new else change(s, WIN["winter"], WIN["fall"]),
        "cpt": s["cost"] / s["trips"],
        "cost": s["cost"],
        "revenue": s["revenue"],
        "rating": s["rating"],
        "minutes": s["avg_minutes"],
        "empty": s["empty_pct"] / 100,
        "full": s["full_pct"] / 100,
        "visits": s["rebalance_visits"],
        "springWeek": s["pilot_before"]["trips_per_week"],
        "summerWeek": s["pilot_after"]["trips_per_week"],
        "springMin": s["pilot_before"]["avg_minutes"],
        "summerMin": s["pilot_after"]["avg_minutes"],
        "springEmpty": s["pilot_before"]["empty_pct"] / 100,
        "summerEmpty": s["pilot_after"]["empty_pct"] / 100,
        "springCpt": s["pilot_before"]["cost_per_trip"],
        "summerCpt": s["pilot_after"]["cost_per_trip"],
    }

total = sum(s["trips"] for s in S)
assert total == sum(sum(s["weekly_trips"]) for s in S)
n_st = len(S)
by_trips = sorted(S, key=lambda s: -s["trips"])
busiest, quietest = by_trips[0], by_trips[-1]
assert quietest in new, "step 1 note says the quietest station opened in April"

# Step 2: transit hubs
HUB = "Transit hub"
hubs = [s for s in S if s["type"] == HUB]
hub_share = sum(s["trips"] for s in hubs) / total
hub_top10 = sum(1 for s in by_trips[:10] if s["type"] == HUB)
assert by_trips[0]["type"] == HUB

# Step 3: winter to spring, stations open all year
spr = {s["id"]: V[s["id"]]["spring"] for s in old}
assert all(v > 0 for v in spr.values()), "card says every station rose"
type_spr = {
    t: group_change([s for s in old if s["type"] == t], WIN["winter"], WIN["spring"])
    for t in d["station_types"]
}
PARK = "Park or waterfront"
assert max(type_spr, key=type_spr.get) == PARK and min(type_spr, key=type_spr.get) == "Campus", (
    "card names parks first and campus last"
)
spr_sorted = sorted(old, key=lambda s: -spr[s["id"]])

# Step 4: newcomers
run = sorted(S, key=lambda s: -V[s["id"]]["run"])
assert all(run.index(s) >= n_st // 2 for s in new), (
    "card says every new station sits in the bottom half"
)
best_new = next(s for s in run if s in new)
best_new_rank = run.index(best_new) + 1
best_new_hood_old = [s for s in old if s["hood"] == best_new["hood"]]
best_new_beats = sum(1 for s in best_new_hood_old if V[s["id"]]["run"] < V[best_new["id"]]["run"])
new_hoods = [h for h in HOODS if any(s["hood"] == h for s in new)]

# Step 5: pilot against control, spring to summer
pil_chg = group_change(pil, WIN["spring"], WIN["summer"])
ctl_chg = group_change(ctl, WIN["spring"], WIN["summer"])
rel = (1 + pil_chg) / (1 + ctl_chg) - 1
assert pil_chg < 0 and ctl_chg < 0 and rel > 0, "card says both fell and the pilot fell less"
assert min(V[s["id"]]["summer"] for s in pil) > max(V[s["id"]]["summer"] for s in ctl), (
    "card says every pilot station did better than every other station"
)

# Step 6: bridge closure
RIV = "riverside"
riv = [s for s in S if s["hood"] == RIV]
rest = [s for s in S if s["hood"] != RIV]
riv_chg = group_change(riv, WIN["bridgeBefore"], WIN["bridgeDuring"])
rest_chg = group_change(rest, WIN["bridgeBefore"], WIN["bridgeDuring"])
st_riv = [V[s["id"]]["bridge"] for s in riv]
assert max(st_riv) < 0 and max(st_riv) < min(V[s["id"]]["bridge"] for s in rest), (
    "card says every Riverside station fell further than any other station"
)
assert rest_chg > 0, "card says the rest of the network rose"
riv_after = group_change(riv, WIN["bridgeBefore"], [bridge_w + 4, bridge_w + 7])

# Step 7 and the headline: winter to fall, stations open all year
old_pil = [s for s in old if s["pilot"]]
old_ctl = [s for s in old if not s["pilot"]]
fall_pil = group_change(old_pil, WIN["winter"], WIN["fall"])
fall_ctl = group_change(old_ctl, WIN["winter"], WIN["fall"])
low_pil = min(V[s["id"]]["fall"] for s in old_pil)
hi_ctl = max(V[s["id"]]["fall"] for s in old_ctl)
assert low_pil > hi_ctl, "card says every pilot station finished above every other station"
assert fall_pil > fall_ctl > 0, "headline says both rose and the pilot rose more"
hood_fall = {
    h: group_change([s for s in old if s["hood"] == h], WIN["winter"], WIN["fall"]) for h in HOODS
}
top_hood = max(hood_fall, key=hood_fall.get)
assert HOODS[top_hood]["pilot"]

# Weekly panels
hood_weekly = {
    h: [sum(s["weekly_trips"][i] for s in S if s["hood"] == h) for i in range(NW)] for h in HOODS
}
camp = [sum(s["weekly_trips"][i] for s in S if s["type"] == "Campus") for i in range(NW)]
camp_dip = (camp[21] + camp[22]) / (camp[19] + camp[20]) - 1
assert camp_dip < 0
fall_peaks = {month(max(range(WIN["fall"][0], NW), key=lambda i: hood_weekly[h][i])) for h in HOODS}
assert len(fall_peaks) == 1, "heading says every neighborhood peaks in the same fall month"
fall_peak = fall_peaks.pop()
for h in HOODS:
    hs = [s for s in S if s["hood"] == h]
    assert group_change(hs, WIN["winter"], WIN["spring"]) > 0, (
        "prose says every neighborhood rose in spring"
    )
    assert group_change(hs, WIN["spring"], WIN["summer"]) < 0, (
        "prose says every neighborhood sagged in summer"
    )
riv_low = min(range(bridge_w, bridge_w + 4), key=lambda i: hood_weekly[RIV][i])
uni_low = min((21, 22), key=lambda i: hood_weekly["university-hill"][i])

# Scatter
cpt = {s["id"]: V[s["id"]]["cpt"] for s in S}
low_rated = min(S, key=lambda s: s["rating"])
assert low_rated is busiest, "heading says the busiest station is the worst rated"
dear = max(S, key=lambda s: cpt[s["id"]])
dear_year = max(S, key=lambda s: s["cost"])
dear10 = sorted(S, key=lambda s: -cpt[s["id"]])[:10]
dear10_within = n_st - min(by_trips.index(s) for s in dear10)
assert dear10_within <= 15, "heading says the costliest trips start at the quietest stations"
med_cpt = sorted(cpt.values())[len(cpt) // 2]

# ---------------------------------------------------------------- words
pilot_names = join(hname(h) for h in HOODS if h in P["neighborhoods"])
title = f"Pilot-neighborhood stations ended the year {pct(fall_pil)} above winter, against {pct(fall_ctl)} elsewhere"
assert len(title.split()) <= 20 and ";" not in title

meta = {
    "title": title,
    "dek": (
        f"We followed every one of Riverton Bikes' {n_st} stations through {YEAR}. "
        f"An e-bike pilot began in three neighborhoods in July, and their stations kept more riders than any station outside them. "
        "Seasons drive most of the swings, so the pilot is judged against the other neighborhoods over the same weeks."
    ),
    "simulated": True,
    "source": "Riverton Bikes station data (riverton.json)",
    "period": f"52 weeks from {day(0)} to {day(NW - 1)}, {YEAR}",
    "tiles": [
        {
            "value": fmt(total),
            "label": f"Trips in {YEAR}",
            "detail": f"about {fmt(total / NW)} a week across {n_st} stations",
        },
        {
            "value": pct(hub_share),
            "label": "Share of trips at transit hubs",
            "detail": f"from {len(hubs)} hubs, which are {pct(len(hubs) / n_st)} of stations",
        },
        {
            "value": spct(pil_chg),
            "label": "Spring to summer, pilot neighborhoods",
            "detail": f"against {spct(ctl_chg)} in the other three, over the same weeks",
        },
        {
            "value": spct(riv_chg),
            "label": "Riverside, bridge closed",
            "detail": f"against {spct(rest_chg)} for the rest of the network, same four weeks",
        },
        {
            "value": spct(fall_pil),
            "label": "Winter to fall, pilot neighborhoods",
            "detail": f"against {spct(fall_ctl)} elsewhere, stations open all year",
        },
    ],
    "method": [
        f"Every number on this page is computed from one file when the page is built: {n_st} stations, each with 52 weeks of trips.",
        f"Winter is {day(WIN['winter'][0])} to {day(WIN['winter'][1])}, spring {day(WIN['spring'][0])} to {day(WIN['spring'][1])}, "
        f"summer {day(WIN['summer'][0])} to {day(WIN['summer'][1])} and fall {day(WIN['fall'][0])} to {day(WIN['fall'][1])}. "
        "Each change compares average weekly trips in two windows. Group changes add the stations up first, so busy stations count for more.",
        f"Spring and summer are the pilot's own before and after windows. Both include the seasons, so the pilot is judged against the other three neighborhoods: {pct(rel)} is how much better the pilot's ratio of summer to spring was than theirs.",
        f"The bridge comparison uses the four weeks from {day(bridge_w)} against the four weeks before. Stations that opened in {YEAR} have no winter and are left out of winter comparisons.",
        "Cost per trip is the station's yearly cost divided by its trips. The rating is the riders' average score, a judgment, not a measurement.",
    ],
    "limits": [
        "This is dummy data for layout review. No real city, network or rider is described.",
        "The pilot comparison shows a difference, not its cause. The pilot neighborhoods were not chosen at random, and the data has no measure of noise, so the page shows no uncertainty bands.",
        "Several street corners share a name across neighborhoods; the page always names the neighborhood with the station.",
        f"The price change on {day(EV['Price change']['week'])} is marked on the weekly panels but not analyzed.",
    ],
}

labels = {
    "group": {h["id"]: h["name"] for h in d["neighborhoods"]},
    "category": {t: t for t in d["station_types"]},
}
group_notes = {
    h["id"]: h["kind"] + (", e-bike pilot" if h["pilot"] else "") for h in d["neighborhoods"]
}

roles = {
    "pilot": {"label": "E-bike pilot neighborhoods", "color": 1},
    "new": {"label": f"Opened in {YEAR}", "color": 2},
    "other": {"label": "Other neighborhoods", "color": "neutral"},
}

measures = {
    "trips": {
        "label": "Trips in the year",
        "axis": "trips in the year",
        "format": "count",
        "unit": " trips",
    },
    "spring": {
        "label": "Winter to spring",
        "axis": "change in average weekly trips",
        "format": "change",
        "missing": "not open in winter",
    },
    "run": {
        "label": "Weekly, Apr to Dec",
        "axis": "average weekly trips",
        "format": "count",
        "unit": " a week",
    },
    "summer": {
        "label": "Spring to summer",
        "axis": "change in average weekly trips",
        "format": "change",
    },
    "bridge": {
        "label": "Bridge weeks",
        "axis": "change in average weekly trips",
        "format": "change",
    },
    "fall": {
        "label": "Winter to fall",
        "axis": "change in average weekly trips",
        "format": "change",
        "missing": "not open in winter",
    },
    "cpt": {
        "label": "Cost per trip",
        "axis": "cost per trip",
        "format": "money",
        "dp": 2,
        "better": "lower",
    },
    "cost": {
        "label": "Cost for the year",
        "axis": "cost for the year",
        "format": "money",
        "dp": 0,
        "better": "lower",
    },
    "revenue": {"label": "Revenue", "axis": "revenue for the year", "format": "money", "dp": 0},
    "rating": {
        "label": "Rider rating",
        "axis": "rider rating, 1 to 5",
        "format": "decimal",
        "dp": 2,
        "judged": True,
        "unit": " of 5",
    },
    "minutes": {
        "label": "Average trip",
        "axis": "minutes",
        "format": "decimal",
        "dp": 1,
        "unit": " min",
    },
    "empty": {
        "label": "Hours with no bikes",
        "axis": "share of hours",
        "format": "share",
        "dp": 1,
        "better": "lower",
    },
    "full": {
        "label": "Hours with no free dock",
        "axis": "share of hours",
        "format": "share",
        "dp": 1,
        "better": "lower",
    },
    "visits": {"label": "Truck visits", "axis": "visits a year", "format": "count"},
    "springWeek": {"label": "Trips a week, spring", "format": "count"},
    "summerWeek": {"label": "Trips a week, summer", "format": "count"},
    "springMin": {"label": "Average trip, spring", "format": "decimal", "dp": 1},
    "summerMin": {"label": "Average trip, summer", "format": "decimal", "dp": 1},
    "springEmpty": {"label": "No bikes, spring", "format": "share", "dp": 1},
    "summerEmpty": {"label": "No bikes, summer", "format": "share", "dp": 1},
    "springCpt": {"label": "Cost per trip, spring", "format": "money", "dp": 2},
    "summerCpt": {"label": "Cost per trip, summer", "format": "money", "dp": 2},
}


def r(x, dp=4):
    return None if x is None else round(x, dp)


items = []
for s in S:
    tags = (["pilot"] if s["pilot"] else []) + (["new"] if s in new else [])
    items.append(
        {
            "id": s["id"],
            "name": s["name"],
            "group": s["hood"],
            "category": s["type"],
            "tags": tags,
            "meta": [f"{s['docks']} docks", f"opened {s['opened']}"],
            "values": {k: r(v) for k, v in V[s["id"]].items()},
            "series": s["weekly_trips"],
        }
    )

hub_top = next(s for s in by_trips if s["type"] == HUB)
spr_top, spr_low = spr_sorted[0], spr_sorted[-1]
PILOT = {"by": "tag", "in": ["pilot"]}

steps = [
    {
        "title": f"{n_st} stations, one year",
        "text": [
            f"Each row is a station and each dot its trips in {YEAR}. {busiest['name']} in {hname(busiest['hood'])} led with {fmt(busiest['trips'])}. "
            f"{quietest['name']} in {hname(quietest['hood'])}, open only since April, logged {fmt(quietest['trips'])}."
        ],
        "head": f"Trips in {YEAR}, every station",
        "sub": "One row per station, sorted by trips.",
        "measure": "trips",
        "notes": [
            {
                "item": busiest["id"],
                "text": f"{busiest['name']}: {fmt(busiest['trips'])} trips, the most",
                "side": "left",
            },
            {
                "item": quietest["id"],
                "text": f"{quietest['name']}: {fmt(quietest['trips'])}, open since April",
                "side": "right",
            },
        ],
    },
    {
        "title": "The hubs carry the network",
        "text": [
            f"The {len(hubs)} [[ink|transit hubs]] are {pct(len(hubs) / n_st)} of the stations but carried {pct(hub_share)} of the trips. "
            f"{word(hub_top10).capitalize()} of the 10 busiest stations are hubs."
        ],
        "head": "The transit hubs",
        "sub": "Transit hubs in black; every other station in gray.",
        "measure": "trips",
        "highlight": {"by": "category", "in": [HUB]},
        "notes": [
            {
                "item": hub_top["id"],
                "text": f"{len(hubs)} hubs: {pct(hub_share)} of all trips",
                "side": "left",
            }
        ],
    },
    {
        "title": "Spring lifted every station",
        "text": [
            f"Now each dot is the change in weekly trips from winter to spring. All {len(old)} stations open since January rose, "
            f"by {spct(min(spr.values()))} to {spct(max(spr.values()))}. [[ink|Park and waterfront]] stations rose most, "
            f"{spct(type_spr[PARK])} together; campus stations least, {spct(type_spr['Campus'])}."
        ],
        "head": "Change in weekly trips, winter to spring",
        "sub": "Stations open since January. Park and waterfront stations in black.",
        "measure": "spring",
        "highlight": {"by": "category", "in": [PARK]},
        "missing": f"{len(new)} stations opened in April: no winter to compare",
        "notes": [
            {
                "item": spr_top["id"],
                "text": f"{spr_top['name']}, a {spr_top['type'].lower()} stop: {spct(spr[spr_top['id']])}",
                "side": "left",
            },
            {
                "item": spr_low["id"],
                "text": f"smallest rise, {spct(spr[spr_low['id']])}: still up",
                "side": "right",
            },
        ],
    },
    {
        "title": "The newcomers start small",
        "text": [
            f"The [[new|{word(len(new))} stations that opened on {day(expansion_w)}]] had no winter, so here each dot is average weekly trips from April to December. "
            f"All {word(len(new))} sit in the bottom half. The best, {best_new['name']} in {hname(best_new['hood'])}, ranks {best_new_rank} of {n_st} "
            f"and already beats {best_new_beats} of the {len(best_new_hood_old)} older stations there."
        ],
        "head": "Average weekly trips, April to December",
        "sub": f"Stations that opened on {day(expansion_w)} in orange.",
        "measure": "run",
        "highlight": {"by": "tag", "in": ["new"]},
        "paint": [{"match": {"by": "tag", "in": ["new"]}, "role": "new"}],
        "rest": "ghost",
        "notes": [
            {
                "item": best_new["id"],
                "text": f"{best_new['name']}, the busiest newcomer: {fmt(V[best_new['id']]['run'])} a week",
                "side": "right",
            }
        ],
    },
    {
        "title": "July: the pilot holds its riders",
        "text": [
            f"Each dot is now the change from spring to summer. Trips fell everywhere as summer wore on, but the [[pilot|{len(pil)} pilot stations]] "
            f"changed by {spct(pil_chg)} together, against {spct(ctl_chg)} for the [[other|{len(ctl)} others]]: {pct(rel)} better than control. "
            "Every pilot station did better than every station outside the pilot."
        ],
        "head": "Change in weekly trips, spring to summer",
        "sub": "E-bike pilot neighborhoods in blue, the other three in gray.",
        "measure": "summer",
        "paint": [{"match": PILOT, "role": "pilot"}],
        "rest": "other",
        "refs": [
            {
                "value": r(pil_chg),
                "label": f"pilot together {spct(pil_chg)}",
                "role": "pilot",
                "side": "right",
            },
            {
                "value": r(ctl_chg),
                "label": f"others together {spct(ctl_chg)}",
                "role": "other",
                "side": "left",
            },
        ],
    },
    {
        "title": "September: Riverside loses its bridge",
        "text": [
            f"Each dot compares the four weeks the Ferry Street bridge was shut, from {day(bridge_w)}, with the four weeks before. "
            f"All {len(riv)} [[ink|Riverside]] stations fell, by {pct(-max(st_riv))} to {pct(-min(st_riv))}, while the rest of the network rose {spct(rest_chg)}."
        ],
        "head": "Change in weekly trips while the bridge was closed",
        "sub": "Four weeks closed against the four weeks before. Riverside in black.",
        "measure": "bridge",
        "highlight": {"by": "group", "in": [RIV]},
        "refs": [
            {
                "value": r(riv_chg),
                "label": f"Riverside together {spct(riv_chg)}",
                "role": "ink",
                "side": "left",
            },
            {
                "value": r(rest_chg),
                "label": f"rest of network {spct(rest_chg)}",
                "role": "other",
                "side": "right",
            },
        ],
    },
    {
        "title": "December: the pilot neighborhoods finish on top",
        "text": [
            f"Last, the change from winter to fall for the {len(old)} stations open all year, grouped by neighborhood. "
            f"Every [[pilot|pilot-neighborhood station]] finished further above winter than any station elsewhere: "
            f"{spct(low_pil)} at the lowest, against {spct(hi_ctl)} at the highest outside. {hname(top_hood)} led, at {spct(hood_fall[top_hood])}."
        ],
        "head": "Change in weekly trips, winter to fall, by neighborhood",
        "sub": "Stations open since January. Ticks mark each neighborhood as a whole.",
        "measure": "fall",
        "paint": [{"match": PILOT, "role": "pilot"}],
        "rest": "other",
        "fade": {"by": "tag", "in": ["new"]},
        "groupBy": {
            "values": {h: r(v) for h, v in hood_fall.items()},
            "notes": {
                h: spct(v) + (", pilot" if HOODS[h]["pilot"] else "") for h, v in hood_fall.items()
            },
        },
        "band": {
            "from": r(hi_ctl),
            "to": r(low_pil),
            "role": "pilot",
            "label": "no station in this gap",
        },
        "notes": [
            {
                "value": r(hood_fall[top_hood]),
                "group": top_hood,
                "text": f"{hname(top_hood)} as a whole, {spct(hood_fall[top_hood])}: the strongest finish",
            }
        ],
    },
]

assert (
    busiest["name"] in steps[0]["text"][0] and fmt(busiest["trips"]) in steps[0]["notes"][0]["text"]
)

data = {
    "meta": meta,
    "labels": labels,
    "noun": {"one": "station", "many": "stations"},
    "groupNoun": "neighborhoods",
    "groupNotes": group_notes,
    "roles": roles,
    "identity": {"paint": [{"match": PILOT, "role": "pilot"}], "rest": "other"},
    "total": "trips",
    "measures": measures,
    "items": items,
    "story": {
        "intro": [
            f"Riverton Bikes is a made-up bike-share network with {n_st} stations in six neighborhoods. Its year had three turning points. "
            f"On {day(expansion_w)}, [[new|{word(len(new))} new stations]] opened in {join(hname(h) for h in new_hoods)}. "
            f"On {day(P['start_week'])}, an [[pilot|e-bike pilot]] started in {pilot_names}. "
            f"And on {day(bridge_w)} the Ferry Street bridge into Riverside closed for four weeks.",
            "Below, every station is one row. Scroll, or use the step buttons, to watch the stations move through the year. "
            "Seasons drive most of the swings, so the fair test of the pilot is its stations against the "
            "[[other|other three neighborhoods]] over the same weeks, not summer against spring.",
        ],
        "steps": steps,
    },
    "trend": {
        "heading": f"All six neighborhoods share one shape: up in spring, down in late summer, a peak in {fall_peak}",
        "lede": (
            f"Each panel is one neighborhood's weekly trips. Spring lifts all six, trips sag through late summer, and all six reach their fall peak in {fall_peak}. "
            f"Two dips break the pattern. Riverside's is the bridge; in the four weeks after it reopened, Riverside ran {pct(riv_after)} above its level before the closure. "
            f"University Hill's, in early June, is its campus stations, down {pct(-camp_dip)} from the two weeks before."
        ),
        "title": f"Weekly trips by neighborhood, {YEAR}",
        "caption": "Hover any panel to read the same week in all six. Click a panel to filter the page to that neighborhood. "
        "Blue panels are the e-bike pilot neighborhoods; the shaded part is the pilot.",
        "periods": WEEKS,
        "periodName": "Week of",
        "unit": "trips",
        "totalLabel": "in the year",
        "events": [
            {"at": e["week"], "label": e["label"], "short": e["short"].lower()} for e in d["events"]
        ],
        "paint": [{"match": {"by": "group", "in": P["neighborhoods"]}, "role": "pilot"}],
        "shade": {"match": {"by": "group", "in": P["neighborhoods"]}, "from": P["start_week"]},
        "notes": [
            {"group": RIV, "at": riv_low, "text": "bridge closed"},
            {"group": "university-hill", "at": uni_low, "text": "campus dip"},
        ],
    },
    "scatter": {
        "heading": "The busiest station is the worst rated, and the costliest trips start at the quietest stations",
        "lede": (
            f"Cost and rating tell different stories. {low_rated['name']} in {hname(low_rated['hood'])}, the busiest station on the network, "
            f"has the lowest rider rating, {low_rated['rating']:.2f} out of 5. Per trip, the dearest station is {dear['name']} in {hname(dear['hood'])} "
            f"at {money2(cpt[dear['id']])}, against a median of {money2(med_cpt)}. All ten of the costliest stations per trip are among the {dear10_within} quietest."
        ),
        "title": "Cost against rider rating, one dot per station",
        "caption": f"Cost is measured; the rating is riders' judgment, on a scale of 1 to 5. Dot size is trips in the year. Hollow dots opened in {YEAR}. Click a dot to open its record.",
        "y": "rating",
        "size": "trips",
        "x": [
            {
                "measure": "cpt",
                "button": "Per trip",
                "notes": [
                    {
                        "item": low_rated["id"],
                        "text": f"{low_rated['name']}: busiest station, lowest rating",
                    },
                    {
                        "item": dear["id"],
                        "text": f"{dear['name']}: {money2(cpt[dear['id']])} a trip",
                    },
                ],
            },
            {
                "measure": "cost",
                "button": "For the year",
                "notes": [
                    {
                        "item": low_rated["id"],
                        "text": f"{low_rated['name']}: busiest station, lowest rating",
                    }
                ]
                + (
                    []
                    if dear_year is low_rated
                    else [
                        {
                            "item": dear_year["id"],
                            "text": f"{dear_year['name']}: ${fmt(dear_year['cost'])} a year",
                        }
                    ]
                ),
            },
        ],
        "hollow": {"match": {"by": "tag", "in": ["new"]}, "role": "new"},
    },
    "reader": {
        "heading": "Look up any station",
        "lede": "Pick a station from the list, or click any station mark on this page, to see its record, its year week by week and where it stood at each step of the story.",
        "sort": ["trips", "rating", "cpt"],
        "seriesTitle": f"Weekly trips, {YEAR}",
        "facts": [
            {"title": "Use", "rows": ["trips", "minutes", "run"]},
            {"title": "Service", "rows": ["empty", "full", "visits"]},
            {"title": "Money", "rows": ["revenue", "cost", "cpt"]},
            {"title": "Riders", "rows": ["rating"]},
        ],
        "compare": {
            "title": "Spring against summer, the pilot's two windows",
            "left": "Spring",
            "right": "Summer, change",
            "rows": [
                {"label": "Trips a week", "left": "springWeek", "right": "summerWeek"},
                {"label": "Average trip, minutes", "left": "springMin", "right": "summerMin"},
                {"label": "Hours with no bikes", "left": "springEmpty", "right": "summerEmpty"},
                {"label": "Cost per trip", "left": "springCpt", "right": "summerCpt"},
            ],
        },
    },
}

text = json.dumps(data, ensure_ascii=False, indent=1)
assert "\u2014" not in text, "no em dashes"
OUT.write_text(text + "\n")
print(f"wrote {OUT} ({len(text):,} bytes)")
print("headline:", title)
for t in meta["tiles"]:
    print(f"  {t['value']:>8}  {t['label']}")
