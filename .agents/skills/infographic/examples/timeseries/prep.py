#!/usr/bin/env python3
# ruff: noqa: E501  (long lines here are page prose in strings; wrapping them hurts reading)
"""Prepare data.json for the timeseries template from the dummy example dataset.

Usage: python3 -I prep.py
Reads ../data/riverton.json (relative to this script), computes every series, headline, dek, section heading,
chart note and preset, asserts each claim the words make, and writes data.json next to this script in the shape
described by templates/timeseries.schema.json. The page recomputes tiles, tables and the "what changed" heading
from the same series, so this script only checks that the default view agrees with the words.

Build the page with:
    python3 ../../scripts/build.py --template timeseries --data data.json --out timeseries.html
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
WEEKS = d["weeks"]
NW = len(WEEKS)
YEAR = d["year"]
HOODS = {h["id"]: h for h in d["neighborhoods"]}
P = d["pilot"]
EV = {e["short"]: e for e in d["events"]}
BYID = {s["id"]: s for s in S}


def fmt(n):
    return f"{round(n):,}"


def pct(x):
    return f"{round(abs(x) * 100)}%"


def spct(x):
    v = round(x * 100)
    return (MINUS if v < 0 else "+") + f"{abs(v)}%"


def mon(i):
    return date.fromisoformat(WEEKS[i]).strftime("%B")


def day(i):
    dt = date.fromisoformat(WEEKS[i])
    return f"{dt.strftime('%B')} {dt.day}"


def avg(v, a, b):
    return sum(v[a : b + 1]) / (b - a + 1)


# ---------- Members: one per station. A station opened this year is in service from its first week with trips. ----------
in_service = {}
for s in S:
    first = next(i for i, v in enumerate(s["weekly_trips"]) if v > 0) if s["opened"] == YEAR else 0
    in_service[s["id"]] = [i >= first for i in range(NW)]
    if s["opened"] == YEAR:
        assert first == EV["Expansion"]["week"], s["id"]


def series_values(ids):
    trips = [sum(BYID[x]["weekly_trips"][i] for x in ids) for i in range(NW)]
    docks = [sum(BYID[x]["docks"] for x in ids if in_service[x][i]) for i in range(NW)]
    per_dock = [round(t / k, 3) if k else None for t, k in zip(trips, docks, strict=True)]
    return {"trips": trips, "dock": per_dock}


# ---------- Groupings, each a fixed-order list of series so color follows the entity ----------
type_id = {t: "t" + str(i) for i, t in enumerate(d["station_types"])}
pilot_names = ", ".join(HOODS[h]["name"] for h in HOODS if HOODS[h]["pilot"])
control_names = ", ".join(HOODS[h]["name"] for h in HOODS if not HOODS[h]["pilot"])
spec = [
    (
        "hood",
        "Neighborhood",
        "neighborhood",
        "neighborhoods",
        [
            (
                h["id"],
                h["name"],
                f"{h['kind']}, {'e-bike pilot' if h['pilot'] else 'control'}",
                [s["id"] for s in S if s["hood"] == h["id"]],
            )
            for h in d["neighborhoods"]
        ],
    ),
    (
        "type",
        "Station type",
        "station type",
        "station types",
        [
            (type_id[t], t, "Station type", [s["id"] for s in S if s["type"] == t])
            for t in d["station_types"]
        ],
    ),
    (
        "pilot",
        "Pilot against control",
        "group",
        "groups",
        [
            ("pilot", "E-bike pilot", pilot_names, [s["id"] for s in S if s["pilot"]]),
            ("control", "Control", control_names, [s["id"] for s in S if not s["pilot"]]),
        ],
    ),
    (
        "network",
        "Whole network",
        "series",
        "series",
        [("all", "All stations", f"All {len(S)} stations", [s["id"] for s in S])],
    ),
]
labels = {"grouping": {}, "measure": {"trips": "Trips", "dock": "Trips per dock"}, "member": {}}
groupings = []
SER = {}
for gid, glabel, one, many, rows in spec:
    labels["grouping"][gid] = glabel
    labels[gid] = {}
    g = {"id": gid, "singular": one, "plural": many, "series": []}
    SER[gid] = {}
    for sid, name, sub, ids in rows:
        labels[gid][sid] = name
        vals = series_values(ids)
        SER[gid][sid] = vals["trips"]
        g["series"].append({"id": sid, "sub": sub, "members": ids, "values": vals})
    assert sorted(x for sr in g["series"] for x in sr["members"]) == sorted(s["id"] for s in S), gid
    groupings.append(g)
G = {g["id"]: g for g in groupings}

# ---------- Headline: two peaks, almost double the winter low ----------
net = SER["network"]["all"]
assert sum(net) == sum(s["trips"] for s in S)
busiest = max(range(NW), key=lambda i: net[i])
quietest = min(range(NW), key=lambda i: net[i])
# The page's second-peak rule: the busiest period at least 15% of the periods away (8 of 52 weeks) from the busiest,
# with a dip of at least 25% between them. The same rule runs in the template for the tiles.
gap = max(3, round(NW * 0.15))
assert gap == 8
far = [i for i in range(NW) if abs(i - busiest) >= gap]
other = max(far, key=lambda i: net[i])
lo, hi = sorted((busiest, other))
trough = min(range(lo, hi + 1), key=lambda i: net[i])
assert net[trough] < 0.75 * min(net[busiest], net[other]), "two separate peaks"
first_peak, second_peak = lo, hi
assert mon(first_peak) == "June" and mon(second_peak) == "November", (
    day(first_peak),
    day(second_peak),
)
assert date.fromisoformat(WEEKS[quietest]) < date(YEAR, 3, 20), "the low is in winter"
r1, r2 = net[first_peak] / net[quietest], net[second_peak] / net[quietest]
assert min(r1, r2) >= 1.85 and max(r1, r2) < 2.0, "headline says almost double"
headline = f"{d['city']}'s weekly bike trips peaked twice in {YEAR}, in {mon(first_peak)} and {mon(second_peak)}, at almost double the winter low"

# ---------- Dek ----------
dek_lull = net[trough] / net[first_peak] - 1
winter = net[0:12]
assert max(winter) / min(winter) < 1.1, "dek says trips held near one level through the winter"
dek = (
    f"Trips held near {fmt(round(avg(net, 0, 11), -2))} a week through the winter and climbed to {fmt(net[first_peak])} "
    f"in the week of {day(first_peak)}. They slid {pct(dek_lull)} into {mon(trough)}, then set the year's high of "
    f"{fmt(net[second_peak])} in the week of {day(second_peak)}. Pick any stretch of weeks in the strip under the chart, "
    f"and every line, tile and table on the page follows it."
)

# ---------- Heat strip heading: every row has the same two seasons ----------
for gk in ("hood", "type", "pilot"):
    for sid, v in SER[gk].items():
        p1 = max(range(0, 34), key=lambda i: v[i])
        p2 = max(range(34, NW), key=lambda i: v[i])
        t = min(range(p1, p2), key=lambda i: v[i])
        assert mon(p1) in ("June", "July") and mon(p2) == "November" and mon(t) == "September", (
            gk,
            sid,
            p1,
            p2,
            t,
        )
        assert v[t] < 0.65 * min(v[p1], v[p2]), (gk, sid)
h_heat = "Every neighborhood and station type has the same two busy seasons, early summer and November, with a September lull between them"

# ---------- Main chart heading: the same neighborhood led and trailed every week ----------
hood_rows = SER["hood"]
lead = {max(hood_rows, key=lambda k: hood_rows[k][i]) for i in range(NW)}
tail = {min(hood_rows, key=lambda k: hood_rows[k][i]) for i in range(NW)}
assert len(lead) == 1 and len(tail) == 1, (lead, tail)
lead, tail = lead.pop(), tail.pop()
h_main = f"{labels['hood'][lead]} had the most trips and {labels['hood'][tail]} the fewest in every one of the {NW} weeks"

# ---------- Chart notes, one or two per grouping, each anchored to a series and a period ----------
bridge = EV["Bridge closed"]["week"]
assert "4 weeks" in EV["Bridge closed"]["label"]
bridge_end = bridge + 3
riv = hood_rows["riverside"]
rest = [sum(hood_rows[k][i] for k in hood_rows if k != "riverside") for i in range(NW)]
riv_chg = avg(riv, bridge, bridge_end) / avg(riv, bridge - 4, bridge - 1) - 1
rest_chg = avg(rest, bridge, bridge_end) / avg(rest, bridge - 4, bridge - 1) - 1
assert riv_chg < 0 and riv_chg < rest_chg - 0.1, (riv_chg, rest_chg)
camp_id = type_id["Campus"]
camp = SER["type"][camp_id]
camp_dip = (camp[21] + camp[22]) / (camp[19] + camp[20]) - 1
assert camp_dip < -0.3 and all(camp[i] < min(camp[19], camp[20], camp[23]) for i in (21, 22))
pil, ctl = SER["pilot"]["pilot"], SER["pilot"]["control"]
a, b = P["before_weeks"], P["after_weeks"]
pil_chg = avg(pil, *b) / avg(pil, *a) - 1
ctl_chg = avg(ctl, *b) / avg(ctl, *a) - 1
rel = (1 + pil_chg) / (1 + ctl_chg) - 1
assert pil_chg < 0 and ctl_chg < 0 and rel > 0.2, (pil_chg, ctl_chg, rel)

G["network"]["notes"] = [
    {
        "series": "all",
        "date": WEEKS[first_peak],
        "pos": "above",
        "text": [f"{mon(first_peak)} peak", f"{fmt(net[first_peak])} trips"],
    },
    {
        "series": "all",
        "date": WEEKS[second_peak],
        "pos": "above",
        "text": ["Busiest week", f"{fmt(net[second_peak])} trips"],
    },
]
G["hood"]["notes"] = [
    {
        "series": "riverside",
        "date": WEEKS[bridge + 1],
        "pos": "below",
        "text": [
            f"Riverside {spct(riv_chg)} while the",
            f"bridge was closed ({spct(rest_chg)} elsewhere)",
        ],
    },
]
G["type"]["notes"] = [
    {
        "series": camp_id,
        "date": WEEKS[21],
        "pos": "below",
        "text": [f"Campus {spct(camp_dip)} in", "two late-May weeks"],
    },
]
G["pilot"]["notes"] = [
    {
        "series": "pilot",
        "date": WEEKS[(b[0] + b[1]) // 2],
        "pos": "above",
        "text": [f"Spring to summer: pilot {spct(pil_chg)},", f"control {spct(ctl_chg)}"],
    },
]

presets = [
    {"id": "year", "label": "Full year", "from": WEEKS[0], "to": WEEKS[-1]},
    {"id": "spring", "label": "Spring, before the pilot", "from": WEEKS[a[0]], "to": WEEKS[a[1]]},
    {"id": "summer", "label": "Summer, with the pilot", "from": WEEKS[b[0]], "to": WEEKS[b[1]]},
    {"id": "pilot", "label": "Both pilot windows", "from": WEEKS[a[0]], "to": WEEKS[b[1]]},
    {
        "id": "bridge",
        "label": "Bridge closure, 4 weeks each side",
        "from": WEEKS[bridge - 4],
        "to": WEEKS[bridge_end + 4],
    },
    {"id": "last13", "label": "Last 13 weeks", "from": WEEKS[NW - 13], "to": WEEKS[-1]},
]

# ---------- Members for the pinned-series panel ----------
members = []
for s in S:
    labels["member"][s["id"]] = s["name"]
    members.append(
        {
            "id": s["id"],
            "attrs": {"hood": HOODS[s["hood"]]["name"], "type": s["type"]},
            "note": f"opened {YEAR}" if s["opened"] == YEAR else None,
            "values": s["weekly_trips"],
        }
    )
for m in members:
    if m["note"] is None:
        del m["note"]

# ---------- Default-view tiles, recomputed here so the words match what the page shows on load ----------
k = 4
start, end = avg(net, 0, k - 1), avg(net, NW - k, NW - 1)
n_new = sum(1 for s in S if s["opened"] == YEAR)

payload = {
    "meta": {
        "title": headline,
        "dek": dek,
        "simulated": True,
        "source": f"{d['system']}, weekly trips at all {len(S)} stations",
        "period": f"every week of {YEAR}, weeks start on Monday",
        "limits": [
            "Dummy data for layout review. Not real. The stations, riders, events and every number here are made up.",
            f"Trips per dock divides trips by the docks at stations in service that week. The {n_new} stations that "
            f"opened in the week of {day(EV['Expansion']['week'])} count from their first week with trips.",
            "The notes on the chart describe what happened in the data around a dated event. They do not prove the "
            "event caused it: the e-bike pilot neighborhoods were chosen, not drawn at random, and the seasons move "
            "every line at once.",
            "Station types and neighborhoods are both fixed lists in a fixed color order; a color stays with its group "
            "when you hide other lines.",
        ],
        "footer": "The network, its stations, riders and events are made up.",
    },
    "time": {"unit": "week", "periods": WEEKS, "rolling": 4},
    "measures": [
        {
            "id": "trips",
            "noun": "trips",
            "unit": "trips a week",
            "dp": 0,
            "sum": True,
            "high": "Busiest",
            "low": "Quietest",
        },
        {
            "id": "dock",
            "noun": "trips per dock",
            "unit": "trips per dock a week",
            "dp": 1,
            "sum": False,
            "high": "Busiest",
            "low": "Quietest",
            "note": "Trips per dock divides trips by the docks at stations in service that week, so new stations count "
            "only from their first week.",
        },
    ],
    "groupings": groupings,
    "members": {"singular": "station", "plural": "stations", "items": members},
    "events": [
        {"date": WEEKS[e["week"]], "short": e["short"], "label": e["label"]} for e in d["events"]
    ],
    "bands": [{"from": WEEKS[bridge], "to": WEEKS[bridge_end], "label": "Bridge closed"}],
    "presets": presets,
    "sections": {"main": {"title": h_main}, "heat": {"title": h_heat}},
    "labels": labels,
}

text = json.dumps(payload, ensure_ascii=False)
assert "\u2014" not in text and "load-bearing" not in text
OUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
print(f"wrote {OUT} ({OUT.stat().st_size:,} bytes)")
print("headline:", headline)
print("dek:", dek)
print(
    f"  first peak {day(first_peak)} {fmt(net[first_peak])}, second peak {day(second_peak)} {fmt(net[second_peak])}, "
    f"low {day(quietest)} {fmt(net[quietest])}, ratios {r1:.3f} {r2:.3f}, trough {day(trough)} {fmt(net[trough])}"
)
print(
    f"  default tiles: busiest {fmt(net[busiest])}, quietest {fmt(net[quietest])}, total {fmt(sum(net))}, "
    f"change {spct(end / start - 1)} ({fmt(start)} to {fmt(end)} a week)"
)
print(
    f"  notes: riverside {spct(riv_chg)} rest {spct(rest_chg)}; campus {spct(camp_dip)}; "
    f"pilot {spct(pil_chg)} control {spct(ctl_chg)} relative {spct(rel)}"
)
