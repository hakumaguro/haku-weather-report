#!/usr/bin/env python3
"""Weather feed builder: fetch Open-Meteo for the cities in cities.json and write ONE small v3/weather.json.

Standard library only. No API key. Small batched requests (CHUNK cities each; Open-Meteo accepts comma-separated coordinates).
Validate before publishing: the new file is checked (every city present, field counts, value ranges) and only then
written. On ANY problem the script writes nothing, prints FAILED and exits 1, so the workflow stops before deploying and
the previous weather.json stays online.

Usage:  python build_weather.py [cities.json] [out_dir]          build (defaults: ./cities.json  ./site)
                                                                  writes out_dir/v3/weather.json + out_dir/index.html
        python build_weather.py --check weather.json [cities.json] validate an existing file only

VERSIONED PATH: the URL is baked into the uploaded VRChat world, so a schema change must never reuse a path.
v3 lives at /v3/weather.json. A future v4 goes to /v4/ (and v3 keeps being written until no world uses it).

JSON schema v3 (every string is plain ASCII, so the tablet's static font atlases can always draw it):
  v      int    schema version (3)
  at     int    fetch time, Unix seconds UTC (the tablet shows "updated X min ago" from this)
  fetchedAt str same time, ISO 8601 UTC, for humans
  src    str    attribution line
  rg     list   regions = picker tabs, in order: [name, tzMin, tzMax, groups] (tz = player UTC offset range, minutes,
                that pre-selects it; groups = list of sub-group names, [] = the region's cities are shown directly)
  c      list   one object per city, in cities.json order:
    id, n, cc   id, display name, country code
    r     int   region index into rg          g  int  sub-group index into rg[r][3] (0 when the region has none)
    utc   int   the city's UTC offset in minutes at fetch time (DST-aware); all times below are the city's local time
    t     int   current temperature, deg C          fl  int  feels like, deg C
    w     int   current WMO weather code (raw)       i   int  icon id 0..8 (see ICONS)      dn int 1 day / 0 night
    hi,lo int   today's max / min, deg C             p   int  today's max rain chance, %
    pn    int   this hour's rain chance, %
    ws    int   wind, km/h (10 m)                    wd  int  wind direction (from), degrees   h int humidity, %
    uv    int   current UV index (rounded; 0 at night)
    sr,ss str   today's sunrise / sunset "HH:MM"
    hr    list  7 hours from the current hour, 1 h apart:  [local hour 0-23, icon, temp C, rain %, day 1/0]
    dy    list  3 days: today, tomorrow, the day after:  [weekday 0=Sun..6=Sat, icon, max C, min C, rain %]
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.open-meteo.com/v1/forecast"
UA = "weather-feed-builder/3.0 (python-urllib; hourly, non-commercial)"
ATTRIBUTION = "Weather data by Open-Meteo.com (CC BY 4.0)"
HOURS = 8                    # this hour + the next 7: the run lands up to ~1 h after fetch, so the tablet can still show 6 future hours (audit R457 B5)
DAYS = 3                     # today + 2
SCHEMA = 3
MAX_REGIONS, MAX_GROUPS, MAX_PER_SCREEN, MAX_CITIES = 8, 12, 12, 120   # tablet: 8 tabs; 12 big buttons per screen
MAX_BYTES = 60_000           # ~340 B per city: 91 cities ~ 31 KB; 120 cities ~ 41 KB
ICONS = ["clear", "partly", "cloudy", "fog", "drizzle", "rain", "snow", "showers", "thunder"]


class Bad(Exception):
    pass


def icon_for(code):
    c = int(code)
    if c == 0: return 0
    if c in (1, 2): return 1
    if c == 3: return 2
    if c in (45, 48): return 3
    if 51 <= c <= 57: return 4
    if 61 <= c <= 67: return 5
    if 71 <= c <= 77 or c in (85, 86): return 6
    if 80 <= c <= 82: return 7
    if c >= 95: return 8
    return 2


def r(x):
    if x is None: raise Bad("missing value in the Open-Meteo reply")
    return int(round(float(x)))


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    regions, cities = cfg["regions"], cfg["cities"]
    if not 1 <= len(regions) <= MAX_REGIONS: raise Bad(f"need 1..{MAX_REGIONS} regions")
    names = [g["name"] for g in regions]
    if len(set(names)) != len(names): raise Bad("duplicate region name")
    for g in regions:
        if not str(g["name"]).isascii(): raise Bad(f"region '{g['name']}' must be plain ASCII")
        lo, hi = g["tz"]
        if not (-720 <= lo <= hi <= 840): raise Bad(f"region '{g['name']}': bad tz range")
        gs = g.get("groups", [])
        if not isinstance(gs, list) or len(gs) > MAX_GROUPS: raise Bad(f"region '{g['name']}': groups must be a list of at most {MAX_GROUPS}")
        if len(set(gs)) != len(gs) or not all(isinstance(x, str) and x and x.isascii() for x in gs):
            raise Bad(f"region '{g['name']}': group names must be unique, non-empty, plain ASCII")
    if not 1 <= len(cities) <= MAX_CITIES: raise Bad(f"need 1..{MAX_CITIES} cities")
    seen, per = set(), {}
    for c in cities:
        for k in ("id", "n", "cc", "r", "lat", "lon"):
            if k not in c: raise Bad(f"city {c.get('id', c)} lacks '{k}'")
        if c["id"] in seen: raise Bad(f"duplicate id {c['id']}")
        seen.add(c["id"])
        for k in ("id", "n", "cc"):
            if not str(c[k]).isascii(): raise Bad(f"{c['id']}: '{k}' must be plain ASCII (tablet font)")
        if c["r"] not in names: raise Bad(f"{c['id']}: unknown region '{c['r']}'")
        gs = regions[names.index(c["r"])].get("groups", [])
        if gs:
            if c.get("g") not in gs: raise Bad(f"{c['id']}: region '{c['r']}' has groups, so 'g' must be one of {gs}")
        elif "g" in c: raise Bad(f"{c['id']}: region '{c['r']}' has no groups, so remove 'g'")
        key = (c["r"], c.get("g", ""))   # one picker screen
        per[key] = per.get(key, 0) + 1
        if per[key] > MAX_PER_SCREEN: raise Bad(f"'{'/'.join(x for x in key if x)}' has more than {MAX_PER_SCREEN} cities (one screen)")
        if not (-90 <= float(c["lat"]) <= 90 and -180 <= float(c["lon"]) <= 180): raise Bad(f"{c['id']}: bad coordinates")
    return regions, cities


CHUNK = 8                    # cities per request: one big 49-city request timed out from GitHub runners (2026-12-17)


def fetch_chunk(cities):
    q = {
        "latitude": ",".join(f"{float(c['lat']):.2f}" for c in cities),
        "longitude": ",".join(f"{float(c['lon']):.2f}" for c in cities),
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,wind_direction_10m,is_day,uv_index",
        "hourly": "temperature_2m,weather_code,precipitation_probability,is_day",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        "timezone": "auto",
        "forecast_days": DAYS,
        "forecast_hours": HOURS,
        "wind_speed_unit": "kmh",
    }
    url = API + "?" + urllib.parse.urlencode(q)
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                if data.get("error"): raise Bad(data.get("reason", "API error"))
                data = [data]
            if len(data) != len(cities): raise Bad(f"got {len(data)} results for {len(cities)} cities")
            return data
        except (urllib.error.URLError, Bad, ValueError, TimeoutError, OSError) as e:
            last = e
            time.sleep(5 * (attempt + 1))
    raise Bad(f"Open-Meteo fetch failed after 4 tries ({cities[0]['id']}..): {last}")


def fetch(cities):
    """Small requests (CHUNK cities each), sequential, with a short pause: polite and robust."""
    out = []
    for k in range(0, len(cities), CHUNK):
        if k: time.sleep(1.5)
        out.extend(fetch_chunk(cities[k:k + CHUNK]))
    return out


def build_city(c, ri, gi, d):
    cur, hrl, day = d["current"], d["hourly"], d["daily"]
    hourly = [[int(hrl["time"][s][11:13]), icon_for(hrl["weather_code"][s]), r(hrl["temperature_2m"][s]),
               r(hrl["precipitation_probability"][s] or 0), int(hrl["is_day"][s])] for s in range(HOURS)]
    days = [[dt.date.fromisoformat(day["time"][k]).isoweekday() % 7, icon_for(day["weather_code"][k]),
             r(day["temperature_2m_max"][k]), r(day["temperature_2m_min"][k]), r(day["precipitation_probability_max"][k] or 0)]
            for k in range(DAYS)]
    return {
        "id": c["id"], "n": c["n"], "cc": c["cc"], "r": ri, "g": gi,
        "utc": int(d["utc_offset_seconds"]) // 60,
        "t": r(cur["temperature_2m"]), "fl": r(cur["apparent_temperature"]),
        "w": int(cur["weather_code"]), "i": icon_for(cur["weather_code"]), "dn": int(cur["is_day"]),
        "hi": r(day["temperature_2m_max"][0]), "lo": r(day["temperature_2m_min"][0]),
        "p": r(day["precipitation_probability_max"][0] or 0), "pn": r(hrl["precipitation_probability"][0] or 0),
        "uv": r(cur.get("uv_index") or 0), "ws": r(cur["wind_speed_10m"]), "wd": r(cur["wind_direction_10m"]) % 360, "h": r(cur["relative_humidity_2m"]),
        "sr": day["sunrise"][0][11:16], "ss": day["sunset"][0][11:16],
        "hr": hourly, "dy": days,
    }


HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def validate(feed, regions, cities):
    """Every check the tablet relies on. Raises Bad with a plain message."""
    def rng(name, v, lo, hi):
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi: raise Bad(f"{name} = {v!r} is outside {lo}..{hi}")
    if feed.get("v") != SCHEMA: raise Bad(f"schema version is not {SCHEMA}")
    now = int(time.time())
    rng("at", feed.get("at"), now - 3 * 86400, now + 600)
    if [[g[0], g[3]] for g in feed["rg"]] != [[g["name"], g.get("groups", [])] for g in regions]: raise Bad("region/group list differs from cities.json")
    if [c["id"] for c in feed["c"]] != [c["id"] for c in cities]: raise Bad("city list differs from cities.json (a city is missing or out of order)")
    for c in feed["c"]:
        p = c["id"] + "."
        need = {"id", "n", "cc", "r", "g", "utc", "t", "fl", "w", "i", "dn", "hi", "lo", "p", "pn", "uv", "ws", "wd", "h", "sr", "ss", "hr", "dy"}
        if set(c) != need: raise Bad(f"{c['id']}: fields {sorted(set(c) ^ need)} wrong")
        rng(p + "r", c["r"], 0, len(regions) - 1)
        rng(p + "g", c["g"], 0, max(0, len(feed["rg"][c["r"]][3]) - 1))
        rng(p + "utc", c["utc"], -720, 840)
        for k in ("t", "fl", "hi", "lo"): rng(p + k, c[k], -80, 60)
        if c["lo"] > c["hi"]: raise Bad(f"{c['id']}: low above high")
        rng(p + "w", c["w"], 0, 99); rng(p + "i", c["i"], 0, len(ICONS) - 1); rng(p + "dn", c["dn"], 0, 1)
        for k in ("p", "pn", "h"): rng(p + k, c[k], 0, 100)
        rng(p + "uv", c["uv"], 0, 20); rng(p + "ws", c["ws"], 0, 400); rng(p + "wd", c["wd"], 0, 359)
        for k in ("sr", "ss"):
            if not (isinstance(c[k], str) and (HHMM.match(c[k]) or c[k] == "")): raise Bad(f"{c['id']}.{k} = {c[k]!r}")
        if len(c["hr"]) != HOURS or len(c["dy"]) != DAYS: raise Bad(f"{c['id']}: forecast lengths {len(c['hr'])}/{len(c['dy'])}")
        for h in c["hr"]:
            if len(h) != 5: raise Bad(f"{c['id']}: hourly entry {h}")
            rng(p + "hr.hour", h[0], 0, 23); rng(p + "hr.icon", h[1], 0, len(ICONS) - 1); rng(p + "hr.t", h[2], -80, 60)
            rng(p + "hr.p", h[3], 0, 100); rng(p + "hr.day", h[4], 0, 1)
        for d in c["dy"]:
            if len(d) != 5: raise Bad(f"{c['id']}: daily entry {d}")
            rng(p + "dy.wd", d[0], 0, 6); rng(p + "dy.icon", d[1], 0, len(ICONS) - 1)
            rng(p + "dy.max", d[2], -80, 60); rng(p + "dy.min", d[3], -80, 60); rng(p + "dy.p", d[4], 0, 100)
            if d[3] > d[2]: raise Bad(f"{c['id']}: daily min above max")


def build(cities_path, out_dir):
    regions, cities = load_config(cities_path)
    names = [g["name"] for g in regions]
    raw = fetch(cities)
    try:
        def gi(c):
            gs = regions[names.index(c["r"])].get("groups", [])
            return gs.index(c["g"]) if gs else 0
        built = [build_city(c, names.index(c["r"]), gi(c), d) for c, d in zip(cities, raw)]
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise Bad(f"unexpected Open-Meteo reply shape: {e!r}")
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    feed = {"v": SCHEMA, "at": int(now.timestamp()), "fetchedAt": now.strftime("%Y-%m-%dT%H:%MZ"), "src": ATTRIBUTION,
            "rg": [[g["name"], g["tz"][0], g["tz"][1], g.get("groups", [])] for g in regions], "c": built}
    validate(feed, regions, cities)
    text = json.dumps(feed, separators=(",", ":"), ensure_ascii=True)
    if len(text) > MAX_BYTES: raise Bad(f"weather.json would be {len(text)} bytes (cap {MAX_BYTES})")
    validate(json.loads(text), regions, cities)   # what the tablet will read
    vdir = os.path.join(out_dir, f"v{SCHEMA}")
    os.makedirs(vdir, exist_ok=True)
    tmp = os.path.join(vdir, "weather.json.tmp")
    with open(tmp, "w", encoding="ascii", newline="\n") as f: f.write(text)
    os.replace(tmp, os.path.join(vdir, "weather.json"))
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write("<!DOCTYPE html><meta charset=utf-8><title>Weather feed</title>"
                f"<p>Weather feed v{SCHEMA}: <a href=v{SCHEMA}/weather.json>v{SCHEMA}/weather.json</a> ({len(cities)} cities, updated {feed['fetchedAt']}).</p>"
                '<p><a href="https://open-meteo.com/">Weather data by Open-Meteo.com</a>, licensed under '
                '<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>. '
                "Changes: values rounded and reduced to a short summary per city.</p>\n")
    print(f"OK wrote {out_dir}/v{SCHEMA}/weather.json: {len(text)} bytes, {len(cities)} cities, {len(regions)} regions, {feed['fetchedAt']}")


def check(path, cities_path):
    regions, cities = load_config(cities_path)
    with open(path, encoding="ascii") as f:
        validate(json.load(f), regions, cities)
    print(f"OK {path} is valid")


if __name__ == "__main__":
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if len(sys.argv) > 1 and sys.argv[1] == "--check":
            check(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else os.path.join(here, "cities.json"))
        else:
            build(sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "cities.json"),
                  sys.argv[2] if len(sys.argv) > 2 else "site")
    except Exception as e:   # loud, one line; exit 1 keeps the previous file online
        print(f"FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
