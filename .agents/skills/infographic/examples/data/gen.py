"""Dummy data for the infographic samples.

A made-up bike-share network, Riverton Bikes, 2026. Not real.
"""

import json
import math
import random
import sys
from datetime import date, timedelta

rng = random.Random(20261215)

HOODS = [
    {"id": "old-town", "name": "Old Town", "kind": "Dense core"},
    {"id": "riverside", "name": "Riverside", "kind": "Waterfront"},
    {"id": "university-hill", "name": "University Hill", "kind": "Campus"},
    {"id": "mill-district", "name": "Mill District", "kind": "Mixed use"},
    {"id": "east-hollow", "name": "East Hollow", "kind": "Residential"},
    {"id": "airport-flats", "name": "Airport Flats", "kind": "Outer residential"},
]
PILOT = {"riverside", "mill-district", "east-hollow"}  # e-bike pilot neighborhoods from July 1
STATION_TYPES = [
    "Transit hub",
    "Office block",
    "Residential street",
    "Park or waterfront",
    "Campus",
]
STREETS = [
    "Main",
    "Ferry",
    "Elm",
    "Quarry",
    "Canal",
    "Station",
    "Orchard",
    "Union",
    "Harbor",
    "College",
    "Mill",
    "Linden",
    "Granite",
    "Willow",
    "Bridge",
    "Market",
    "Cedar",
    "Foundry",
    "Lake",
    "Summit",
]
CROSS = ["1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "Oak", "Pine", "Ash", "Birch"]

hood_base = {
    "old-town": 1.6,
    "riverside": 1.2,
    "university-hill": 1.35,
    "mill-district": 1.0,
    "east-hollow": 0.7,
    "airport-flats": 0.45,
}
type_mult = {
    "Transit hub": 1.7,
    "Office block": 1.2,
    "Residential street": 0.75,
    "Park or waterfront": 1.05,
    "Campus": 1.25,
}

stations = []
sid = 0
for h in HOODS:
    n = {
        "old-town": 14,
        "riverside": 10,
        "university-hill": 11,
        "mill-district": 10,
        "east-hollow": 9,
        "airport-flats": 6,
    }[h["id"]]
    for _ in range(n):
        sid += 1
        t = rng.choices(
            STATION_TYPES, weights=[2, 3, 4, 2, 3 if h["id"] == "university-hill" else 0.3]
        )[0]
        docks = rng.choice([11, 15, 19, 23, 27, 31])
        opened = rng.choice([2019, 2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026])
        name = f"{rng.choice(STREETS)} St & {rng.choice(CROSS)}"
        demand = (
            hood_base[h["id"]] * type_mult[t] * rng.lognormvariate(0, 0.28) * (docks / 19) ** 0.5
        )
        stations.append(
            {
                "id": f"s{sid:02d}",
                "name": name,
                "hood": h["id"],
                "type": t,
                "docks": docks,
                "opened": opened,
                "pilot": h["id"] in PILOT,
                "_d": demand,
            }
        )

# Weekly trips per station, 52 weeks. Seasonality, events, pilot lift.
EVENTS = [
    {
        "week": 14,
        "label": "New stations open in East Hollow and Airport Flats",
        "short": "Expansion",
    },
    {
        "week": 27,
        "label": "E-bike pilot starts in Riverside, Mill District and East Hollow",
        "short": "E-bike pilot",
    },
    {"week": 30, "label": "Day pass price rises from $8 to $10", "short": "Price change"},
    {
        "week": 37,
        "label": "Ferry Street bridge closes for repairs (4 weeks)",
        "short": "Bridge closed",
    },
]
start = date(2026, 1, 5)
weeks = [(start + timedelta(weeks=w)).isoformat() for w in range(52)]


def _curve(w):
    return 0.55 + 0.45 * math.sin((w - 10) / 52 * 2 * math.pi) ** 2


def season(w):
    if 10 <= w <= 46:
        return _curve(w)
    jitter = rng.random()  # drawn on every branch so the random stream matches earlier versions
    if w > 46:  # ease from the fall level back to winter instead of dropping in one week
        return _curve(46) + (0.54 - _curve(46)) * (w - 46) / 5 + 0.03 * (jitter - 0.5)
    return 0.5 + 0.08 * jitter


for s in stations:
    tr = []
    late = s["opened"] == 2026
    for w in range(52):
        if late and w < 14:
            tr.append(0)
            continue
        v = 95 * s["_d"] * season(w)
        if s["pilot"] and w >= 27:
            v *= 1.28
        if w >= 30:
            v *= 0.97
        if s["hood"] == "riverside" and 37 <= w < 41:
            v *= 0.72
        if w in (21, 22) and s["type"] == "Campus":
            v *= 0.5
        v *= rng.lognormvariate(0, 0.09)
        tr.append(round(v))
    s["weekly_trips"] = tr
    active = [x for x in tr if x]
    s["trips"] = sum(tr)
    pre = [tr[w] for w in range(14, 27)]
    post = [tr[w] for w in range(27, 40)]
    # Station health metrics
    load = s["_d"] / (s["docks"] / 19)
    s["empty_pct"] = round(min(38, max(2, 6 + 9 * (load - 1) + rng.gauss(0, 3))), 1)
    s["full_pct"] = round(
        min(30, max(1, 4 + 6 * (1.2 - load) * (s["type"] == "Office block") + rng.gauss(3, 2))), 1
    )
    s["avg_minutes"] = round(
        max(
            7,
            14
            + (s["type"] == "Park or waterfront") * 7
            - (s["type"] == "Transit hub") * 3
            + rng.gauss(0, 2),
        ),
        1,
    )
    s["rebalance_visits"] = round(
        s["trips"] / 140 * (1 + s["empty_pct"] / 40) * rng.lognormvariate(0, 0.15)
    )
    s["revenue"] = round(
        s["trips"] * (2.1 + (s["type"] == "Park or waterfront") * 1.4) * rng.lognormvariate(0, 0.06)
    )
    s["cost"] = round(s["rebalance_visits"] * 38 + s["docks"] * 210 + (s["pilot"]) * 2600)
    s["rating"] = round(min(4.9, max(2.6, 4.3 - s["empty_pct"] / 25 + rng.gauss(0, 0.18))), 2)
    s["pilot_before"] = {
        "trips_per_week": round(sum(pre) / len(pre)) if any(pre) else None,
        "avg_minutes": round(s["avg_minutes"] - (s["pilot"]) * 0.0 + rng.gauss(0, 0.6), 1),
        "empty_pct": round(max(0.5, s["empty_pct"] + rng.gauss(0, 1.2)), 1),
        "cost_per_trip": None,
    }
    s["pilot_after"] = {
        "trips_per_week": round(sum(post) / len(post)) if any(post) else None,
        "avg_minutes": round(s["avg_minutes"] + (s["pilot"]) * 2.4 + rng.gauss(0, 0.6), 1),
        "empty_pct": round(max(0.5, s["empty_pct"] + (s["pilot"]) * 3.1 + rng.gauss(0, 1.2)), 1),
        "cost_per_trip": None,
    }
    for k, extra in (("pilot_before", 0), ("pilot_after", 1)):
        tpw = s[k]["trips_per_week"]
        if tpw:
            weekly_cost = s["cost"] / 52 + (extra and s["pilot"]) * 95
            s[k]["cost_per_trip"] = round(weekly_cost / tpw, 2)
    s["rider_score"] = None
    del s["_d"]

# Riders: one record per registered rider, for unit and explorer views.
PLANS = ["Annual member", "Monthly member", "Day pass only"]
CHANNELS = ["App store", "Employer program", "Student program", "Walk-up kiosk", "Referral"]
AGE = ["Under 25", "25 to 34", "35 to 49", "50 to 64", "65 and over"]
DIST = ["Under 250 m", "250 to 500 m", "500 m to 1 km", "Over 1 km"]
OUTCOMES = [
    {"id": "weekly", "name": "Rode most weeks", "desc": "Rode in at least 26 of the 52 weeks."},
    {
        "id": "monthly",
        "name": "Rode most months",
        "desc": "Rode in at least 6 months, but fewer than 26 weeks.",
    },
    {"id": "occasional", "name": "Rode now and then", "desc": "Rode in 2 to 5 months."},
    {"id": "once", "name": "Tried it once", "desc": "Rode in only one month."},
    {"id": "never", "name": "Signed up, never rode", "desc": "Registered but took no trips."},
]
riders = []
for i in range(1800):
    hood = rng.choices([h["id"] for h in HOODS], weights=[24, 16, 22, 14, 14, 10])[0]
    dist = rng.choices(
        DIST,
        weights={
            "old-town": [5, 3, 1, 0.3],
            "riverside": [3, 3, 2, 1],
            "university-hill": [4, 3, 1.5, 0.5],
            "mill-district": [2, 3, 3, 1.5],
            "east-hollow": [1, 2, 3, 3],
            "airport-flats": [0.5, 1, 3, 5],
        }[hood],
    )[0]
    channel = rng.choices(
        CHANNELS, weights=[5, 2.5, 2.2 if hood == "university-hill" else 0.6, 2, 1]
    )[0]
    age = rng.choices(
        AGE, weights=[3.5 if channel == "Student program" else 1.5, 3, 2.5, 1.5, 0.7]
    )[0]
    plan = rng.choices(
        PLANS,
        weights=[
            3 if channel == "Employer program" else 1.4,
            1.3,
            2.5 if channel == "Walk-up kiosk" else 1.2,
        ],
    )[0]
    ebike = hood in PILOT
    p = 0.0
    p += {"Under 250 m": 1.2, "250 to 500 m": 0.6, "500 m to 1 km": -0.4, "Over 1 km": -1.3}[dist]
    p += {"Annual member": 1.0, "Monthly member": 0.3, "Day pass only": -1.1}[plan]
    p += {
        "Employer program": 0.6,
        "Student program": 0.3,
        "Walk-up kiosk": -0.6,
        "App store": 0,
        "Referral": 0.2,
    }[channel]
    p += 0.35 * ebike + rng.gauss(0, 0.9)
    if p > 1.5:
        oc = "weekly"
    elif p > 0.6:
        oc = "monthly"
    elif p > -0.3:
        oc = "occasional"
    elif p > -1.2:
        oc = "once"
    else:
        oc = "never"
    trips = {
        "weekly": rng.randint(60, 260),
        "monthly": rng.randint(18, 70),
        "occasional": rng.randint(3, 20),
        "once": rng.randint(1, 3),
        "never": 0,
    }[oc]
    signup_month = (
        rng.choices(range(1, 13), weights=[3, 3, 4, 6, 7, 7, 6, 6, 8, 5, 3, 2])[0]
        if rng.random() < 0.45
        else 0
    )
    riders.append(
        {
            "id": f"r{i + 1:04d}",
            "hood": hood,
            "distance": dist,
            "plan": plan,
            "channel": channel,
            "age": age,
            "ebike_access": ebike,
            "outcome": oc,
            "trips": trips,
            "signed_up": "before 2026" if signup_month == 0 else f"2026-{signup_month:02d}",
            "rating": round(
                min(5, max(1, 3.6 + (oc in ("weekly", "monthly")) * 0.6 + rng.gauss(0, 0.6))), 1
            ),
        }
    )

# Hourly profile by station type: share of a weekday's trips in each hour.
hourly = {}
for t in STATION_TYPES:
    prof = []
    for hr in range(24):
        am = (
            math.exp(-((hr - 8) ** 2) / 2.2)
            * {
                "Transit hub": 1.8,
                "Office block": 1.4,
                "Residential street": 1.1,
                "Park or waterfront": 0.4,
                "Campus": 1.0,
            }[t]
        )
        pm = (
            math.exp(-((hr - 17.5) ** 2) / 3)
            * {
                "Transit hub": 1.6,
                "Office block": 1.5,
                "Residential street": 0.9,
                "Park or waterfront": 0.8,
                "Campus": 1.1,
            }[t]
        )
        mid = (
            math.exp(-((hr - 13) ** 2) / 10)
            * {
                "Transit hub": 0.4,
                "Office block": 0.5,
                "Residential street": 0.5,
                "Park or waterfront": 1.4,
                "Campus": 0.9,
            }[t]
        )
        prof.append(am + pm + mid + 0.03)
    tot = sum(prof)
    hourly[t] = [round(x / tot, 4) for x in prof]

out = {
    "_note": "Dummy data for layout review. Not real.",
    "city": "Riverton",
    "system": "Riverton Bikes",
    "year": 2026,
    "neighborhoods": [h | {"pilot": h["id"] in PILOT} for h in HOODS],
    "station_types": STATION_TYPES,
    "outcomes": OUTCOMES,
    "plans": PLANS,
    "channels": CHANNELS,
    "age_bands": AGE,
    "distance_bands": DIST,
    "weeks": weeks,
    "events": EVENTS,
    "pilot": {
        "start_week": 27,
        "neighborhoods": sorted(PILOT),
        "before_weeks": [14, 26],
        "after_weeks": [27, 39],
        "label": "E-bike pilot",
    },
    "stations": stations,
    "riders": riders,
    "hourly_share_by_type": hourly,
}
with open(sys.argv[1], "w") as fh:
    json.dump(out, fh, separators=(",", ":"))
print(len(stations), "stations", len(riders), "riders", sum(s["trips"] for s in stations), "trips")
