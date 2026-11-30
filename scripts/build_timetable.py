#!/usr/bin/env python3
"""Builds small per-stop Metrolink timetable files for the tram board.

Downloads TfGM's public transport timetable (GTFS, updated nightly), keeps only
Metrolink trams, and writes timetable/<stop code>.json with the departures for
the next few days. Runs once a day on GitHub (see .github/workflows/timetable.yml).
Standard library only, so there is nothing to install.

Data: Contains Transport for Greater Manchester data.
"""
import csv, io, json, os, re, sys, urllib.request, zipfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

GTFS_URL = os.environ.get("GTFS_URL", "https://odata.tfgm.com/opendata/downloads/TfGMgtfsnew.zip")
OUT_DIR = os.environ.get("OUT_DIR", "timetable")
DAYS = 3  # today plus the next two days, so a missed daily run doesn't empty the board
TRAM_ROUTE_TYPES = {"0", "900", "901", "902", "903", "904", "905", "906"}
STOP_CODE = re.compile(r"^(9400ZZMA[A-Z0-9]{3})")  # Metrolink stop codes, e.g. 9400ZZMACHO; platforms add a digit
LONDON = ZoneInfo("Europe/London")


def log(*a):
    print(*a, flush=True)


def rows(z, name, required=True):
    try:
        f = z.open(name)
    except KeyError:
        if required:
            sys.exit(f"The timetable file has no {name}")
        return
    with io.TextIOWrapper(f, encoding="utf-8-sig", newline="") as t:
        for r in csv.DictReader(t):
            yield {k.strip(): (v or "").strip() for k, v in r.items() if k}


def clean(name):
    """'Piccadilly (Manchester Metrolink)' -> 'Piccadilly'"""
    name = re.sub(r"\((?:[^)]*metrolink[^)]*|platform[^)]*|stop [a-z0-9]+)\)", "", name, flags=re.I)
    name = re.sub(r"\b(?:manchester\s+)?metrolink(?:\s+stop)?\b", "", name, flags=re.I)
    name = re.sub(r"\btram\s+stop\b", "", name, flags=re.I)
    return re.sub(r"\s{2,}", " ", name).strip(" ,-–")


def minutes(t):
    m = re.match(r"^(\d+):(\d{2})(?::(\d{2}))?$", t or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def stop_code(s, by_id):
    """The 11-character stop code for a GTFS stop or platform, or None if it isn't a tram stop."""
    for v in (s.get("stop_id"), s.get("stop_code"), (by_id.get(s.get("parent_station")) or {}).get("stop_id"), s.get("parent_station")):
        m = STOP_CODE.match(v or "")
        if m:
            return m.group(1)
    return None


def main():
    log("Downloading", GTFS_URL)
    req = urllib.request.Request(GTFS_URL, headers={"User-Agent": "tram-board-timetable (personal, non-commercial)"})
    with urllib.request.urlopen(req, timeout=300) as r:
        data = r.read()
    log(f"Downloaded {len(data) / 1e6:.1f} MB")
    z = zipfile.ZipFile(io.BytesIO(data))

    metrolink_agencies = {a.get("agency_id", "") for a in rows(z, "agency.txt") if re.search("metrolink", a.get("agency_name", ""), re.I)}
    tram_routes = set()
    for r in rows(z, "routes.txt"):
        tram = r.get("route_type") in TRAM_ROUTE_TYPES or r.get("agency_id", "") in metrolink_agencies
        name = r.get("route_short_name") or r.get("route_long_name") or ""
        if tram and not re.search(r"\bbus\b", name, re.I):  # TfGM tags rail replacement buses as trams too
            tram_routes.add(r["route_id"])
    log("Tram routes:", len(tram_routes))
    if not tram_routes:
        sys.exit("No Metrolink routes found")

    trips = {}
    for t in rows(z, "trips.txt"):
        if t.get("route_id") in tram_routes:
            trips[t["trip_id"]] = {"service": t.get("service_id", ""), "headsign": clean(t.get("trip_headsign", "")), "visits": []}
    log("Tram trips:", len(trips))

    for st in rows(z, "stop_times.txt"):
        trip = trips.get(st.get("trip_id"))
        if trip is None:
            continue
        dep = minutes(st.get("departure_time")) if st.get("departure_time") else minutes(st.get("arrival_time"))
        if dep is None:
            continue
        trip["visits"].append((int(st.get("stop_sequence") or 0), st.get("stop_id", ""), dep))

    stops = {s["stop_id"]: s for s in rows(z, "stops.txt")}
    code_of, names = {}, {}
    for sid, s in stops.items():
        c = stop_code(s, stops)
        if c:
            code_of[sid] = c
            parent = stops.get(s.get("parent_station")) or s
            names.setdefault(c, clean(parent.get("stop_name", "")))

    # Which days each service runs
    today = datetime.now(LONDON).date()
    dates = [today + timedelta(days=i) for i in range(DAYS)]
    keys = [d.strftime("%Y%m%d") for d in dates]
    runs = {k: set() for k in keys}
    day_cols = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for c in rows(z, "calendar.txt", required=False):
        for d, k in zip(dates, keys):
            if c.get("start_date", "") <= k <= c.get("end_date", "") and c.get(day_cols[d.weekday()]) == "1":
                runs[k].add(c.get("service_id"))
    for c in rows(z, "calendar_dates.txt", required=False):
        k = c.get("date")
        if k in runs:
            (runs[k].add if c.get("exception_type") == "1" else runs[k].discard)(c.get("service_id"))

    # Departures per stop per day: [minutes after the day's midnight, destination]
    out, unmatched = {}, set()
    for trip in trips.values():
        visits = sorted(trip["visits"])
        if len(visits) < 2:
            continue
        last_code = code_of.get(visits[-1][1])
        dest = trip["headsign"] or names.get(last_code, "")
        days_running = [k for k in keys if trip["service"] in runs[k]]
        if not days_running or not dest:
            continue
        for _, sid, dep in visits[:-1]:  # a tram's last stop isn't a departure
            code = code_of.get(sid)
            if not code:
                unmatched.add(sid)
                continue
            if code == last_code:
                continue
            for k in days_running:
                out.setdefault(code, {}).setdefault(k, set()).add((dep, dest))

    os.makedirs(OUT_DIR, exist_ok=True)
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    summary = {}
    for code, by_day in out.items():
        days = {}
        for k in keys:
            deps = sorted(by_day.get(k, ()))
            days[f"{k[:4]}-{k[4:6]}-{k[6:]}"] = [[m, d] for m, d in deps]
        with open(os.path.join(OUT_DIR, code + ".json"), "w", encoding="utf-8") as f:
            json.dump({"stop": code, "name": names.get(code, ""), "generated": generated, "days": days}, f, ensure_ascii=False, separators=(",", ":"))
        summary[code] = {"name": names.get(code, ""), "today": len(days[f"{keys[0][:4]}-{keys[0][4:6]}-{keys[0][6:]}"])}
    with open(os.path.join(OUT_DIR, "_summary.json"), "w", encoding="utf-8") as f:
        json.dump({"generated": generated, "source": GTFS_URL, "stops": len(summary), "unmatched_platforms": sorted(unmatched)[:50], "by_stop": dict(sorted(summary.items()))}, f, ensure_ascii=False, indent=1)
    log(f"Wrote {len(summary)} stop files to {OUT_DIR}/")
    if len(summary) < 90:
        sys.exit(f"Only {len(summary)} stops found, expected about 99: check _summary.json")


if __name__ == "__main__":
    main()
