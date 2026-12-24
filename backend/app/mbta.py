"""MBTA round trips: nearby stops, schedules, alerts and predictions, the single-line planner, and one-transfer trips.
"""
from __future__ import annotations
import math
import os
import time as clock
import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo
from app import config
from app.geo import haversine, walk_estimate_minutes
from app.models import QueryInput
from app.upstream import request_json

MBTA_BASE = "https://api-v3.mbta.com"

# Riders say "Green Line D", not "Green-D": Boston line names with the MBTA's official line colors.
MBTA_LINES = {"Red": ("Red Line", "#DA291C"), "Mattapan": ("Mattapan Trolley", "#DA291C"), "Orange": ("Orange Line", "#ED8B00"),
              "Blue": ("Blue Line", "#003DA5"), **{f"Green-{b}": (f"Green Line {b}", "#00843D") for b in "BCDE"}}
SILVER_LINES = {"741": "SL1", "742": "SL2", "743": "SL3", "751": "SL4", "749": "SL5", "746": "SLW"}
MODE_RANK = {"subway": 0, "silver": 1, "bus": 2, "commuter_rail": 3, "ferry": 4}  # prefer the T over buses, buses over Commuter Rail
MBTA_MAX_ROUTE_TRIES = 6  # each route tried costs ~8 MBTA calls; stay well under the rate limit
MIN_STAY = timedelta(hours=1)  # earliest return considered after setting out

def mbta_line(route_id: str) -> dict[str, str]:
    """Display info for an MBTA route ID: the name riders use, the official line color, and a mode used to rank routes (subway first)."""
    if route_id in MBTA_LINES:
        (name, color), mode = MBTA_LINES[route_id], "subway"
    elif route_id in SILVER_LINES:
        name, color, mode = f"Silver Line {SILVER_LINES[route_id]}", "#7C878E", "silver"
    elif route_id.startswith("CR-"):
        name, color, mode = f"{route_id[3:].replace('-', ' ')} Line (Commuter Rail)", "#80276C", "commuter_rail"
    elif route_id.startswith("Boat-"):
        name, color, mode = "MBTA Ferry", "#008EAA", "ferry"
    elif route_id.startswith("Shuttle"):
        name, color, mode = "Shuttle bus", "#FFC72C", "bus"
    else:
        name, color, mode = f"Bus {route_id}", "#FFC72C", "bus"
    return {"id": route_id, "name": name, "color": color, "mode": mode}

def mbta_service_end(t: datetime) -> datetime:
    """End of the MBTA service day containing t; service days run 03:00 to 02:59 next morning."""
    zone = ZoneInfo("America/New_York")
    local = t.astimezone(zone)
    day = local.date() - timedelta(days=1) if local.hour < 3 else local.date()
    return datetime.combine(day + timedelta(days=1), datetime.min.time(), zone).replace(hour=3)

# Demo-mode T trips for the fixture venues beyond walking range:
# (from stop, to stop, route, ride min, last train back (local h, m), walk to first stop min, walk from last stop min).
DEMO_TRANSIT = {
    "demo-pinocchios": ("Park Street", "Harvard", "Red", 13, (0, 47), 3, 3),
    "demo-eventide": ("Park Street", "Fenway", "Green-D", 14, (0, 41), 3, 6),
    "demo-earls": ("Downtown Crossing", "Assembly", "Orange", 12, (0, 38), 3, 5),
}

def local_clock(iso: str) -> str:
    """'12:47 AM' in Boston time, for card text."""
    t = datetime.fromisoformat(iso).astimezone(ZoneInfo("America/New_York"))
    return t.strftime("%I:%M %p").lstrip("0")

def transit_summary(reach: dict[str, Any]) -> str | None:
    """'Red Line, Park Street to Harvard; last train back 12:47 AM', from the plan's own fields only."""
    out = reach.get("outbound")
    if not out or not out.get("line"):
        return None
    text = f"{out['line']['name']}, {out['from_stop']} to {out['to_stop']}"
    if reach.get("total_min") is not None:
        text += f", {reach['total_min']} min door to door"
    last = reach.get("last_return")
    if last:
        text += f"; {'last train back' if last.get('last_of_night') else 'latest train back'} {local_clock(last['depart_at'])}"
    return text

def _resource_trip_id(resource: dict[str, Any]) -> str | None:
    """The trip ID of a schedule or prediction row: the key that joins rows from two stops into one train."""
    return (resource.get("relationships", {}).get("trip", {}).get("data") or {}).get("id")

def _event_time(schedule: dict[str, Any], event: str = "departure") -> datetime | None:
    """Departure (or arrival) time of a schedule row, falling back to the other: a first stop has no arrival time and a
    last stop no departure time."""
    attrs=schedule.get("attributes",{})
    raw = (attrs.get("arrival_time") or attrs.get("departure_time")) if event=="arrival" else (attrs.get("departure_time") or attrs.get("arrival_time"))
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None

_MBTA_STOPS: dict[str, Any] = {}
_MBTA_STOPS_LOCK = asyncio.Lock()  # one 2.7 MB fetch at a time; waiters reuse its result

async def mbta_all_stops() -> list[dict[str, Any]] | None:
    """Every MBTA stop and station (open data, ~8k), fetched at most daily. Nearest-stop search then runs locally, so no
    coordinates (Google Places or the user's) are sent to the MBTA; only stop IDs are, for routes and schedules."""
    if _MBTA_STOPS and clock.time() < _MBTA_STOPS["fresh_until"]:
        return _MBTA_STOPS.get("stops")
    async with _MBTA_STOPS_LOCK:
        if _MBTA_STOPS and clock.time() < _MBTA_STOPS["fresh_until"]:
            return _MBTA_STOPS.get("stops")
        return await _refresh_mbta_stops()

async def _refresh_mbta_stops() -> list[dict[str, Any]] | None:
    """Downloads every stop; on failure, backs off and keeps serving the previous list."""
    headers = {"x-api-key": os.environ["MBTA_API_KEY"]} if os.getenv("MBTA_API_KEY") else None
    data = await request_json("mbta", f"{MBTA_BASE}/stops", {"filter[location_type]": "0,1", "fields[stop]": "name,latitude,longitude,location_type"},
                              headers=headers, timeout=15.0)
    if not data:
        # Back off instead of refetching on every lookup (that would stall requests and trip the shared MBTA breaker);
        # keep serving the previous list if there is one.
        _MBTA_STOPS["fresh_until"] = clock.time() + (300 if _MBTA_STOPS.get("stops") else 60)
        return _MBTA_STOPS.get("stops")
    stops = [{"id": st["id"], "name": a.get("name", "MBTA stop"), "lat": a["latitude"], "lng": a["longitude"], "station": a.get("location_type") == 1}
             for st in data.get("data", []) if (a := st.get("attributes", {})).get("latitude") is not None and a.get("longitude") is not None]
    _MBTA_STOPS.update(fresh_until=clock.time() + 86400, stops=stops)
    return stops

async def mbta_nearby_stops(lat: float, lng: float, radius_m: int = 1200) -> list[dict[str, Any]]:
    """Stops within radius_m, found locally from the cached list: the 3 nearest stations and the 2 nearest other stops."""
    stops = await mbta_all_stops()
    if not stops:
        return []
    near = sorted(({**s, "distance_m": d} for s in stops if (d := haversine(lat, lng, s["lat"], s["lng"])) <= radius_m),
                  key=lambda s: s["distance_m"])
    # Nearest stations cover the subway lines (a nearby bus stop or platform would otherwise crowd them out); plus the closest bus stops.
    return [s for s in near if s["station"]][:3] + [s for s in near if not s["station"]][:2]

async def mbta_routes_at(stop_id: str) -> set[str]:
    """Route IDs that serve a stop."""
    headers={"x-api-key":os.environ["MBTA_API_KEY"]} if os.getenv("MBTA_API_KEY") else None
    data = await request_json("mbta", f"{MBTA_BASE}/routes", {"filter[stop]": stop_id, "page[limit]": 100}, headers=headers)
    return {r["id"] for r in (data or {}).get("data", [])}

async def mbta_schedules(stop_id: str, route_id: str, direction: int, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Scheduled times at one stop for one route and direction between start and end. The API filters by service date,
    so the window is split into MBTA service days (03:00 to 02:59) and the days are fetched concurrently."""
    zone = ZoneInfo("America/New_York")
    local_start, local_end = start.astimezone(zone), end.astimezone(zone)
    # MBTA service days run through 02:59; post-midnight trips belong to the prior service date.
    service_day = (local_start.date() - timedelta(days=1)) if local_start.hour < 3 else local_start.date()
    async def get_for_service_day(day: date) -> list[dict[str, Any]]:
        day_start = datetime.combine(day, datetime.min.time(), zone) + timedelta(hours=3)
        day_end = day_start + timedelta(days=1)
        low, high = max(local_start, day_start), min(local_end, day_end)
        if low >= high:
            return []
        low_minutes = int((low - datetime.combine(day, datetime.min.time(), zone)).total_seconds() // 60)
        high_minutes = int((high - datetime.combine(day, datetime.min.time(), zone)).total_seconds() // 60)
        def hm(minutes: int) -> str:
            return f"{minutes // 60:02d}:{minutes % 60:02d}"
        params = {"filter[stop]": stop_id, "filter[route]": route_id, "filter[direction_id]": direction,
                  "filter[date]": day.isoformat(), "filter[min_time]": hm(low_minutes), "filter[max_time]": hm(high_minutes),
                  "include": "trip,route", "page[limit]": 100, "sort": "departure_time"}
        headers={"x-api-key":os.environ["MBTA_API_KEY"]} if os.getenv("MBTA_API_KEY") else None
        data=await request_json("mbta",f"{MBTA_BASE}/schedules",params,headers=headers)
        return (data or {}).get("data",[])
    days=[]
    cursor=service_day
    last_day=local_end.date()
    while cursor<=last_day:
        days.append(cursor)
        cursor+=timedelta(days=1)
    pages=await asyncio.gather(*(get_for_service_day(day) for day in days))
    return [row for page in pages for row in page]

async def mbta_predictions(stop_id: str, route_id: str, direction: int) -> set[str]:
    """Trip IDs with a live prediction at a stop; used to label the outbound train live rather than only scheduled."""
    params = {"filter[stop]": stop_id, "filter[route]": route_id, "filter[direction_id]": direction,
              "sort": "arrival_time", "page[limit]": 20}
    headers={"x-api-key":os.environ["MBTA_API_KEY"]} if os.getenv("MBTA_API_KEY") else None
    data = await request_json("mbta", f"{MBTA_BASE}/predictions", params, headers=headers)
    trips = set()
    for prediction in (data or {}).get("data", []):
        trip_id = _resource_trip_id(prediction)
        if trip_id:
            trips.add(trip_id)
    return trips

async def mbta_route_alerts(stop_id: str, route_id: str, at: datetime) -> list[dict[str, Any]]:
    """MBTA alerts that affect boarding a route at a stop at that time."""
    # Only alerts active at the trip time: an upcoming weekend suspension must not block tonight's trains.
    params={"filter[stop]":stop_id,"filter[route]":route_id,"filter[activity]":"BOARD","filter[datetime]":at.replace(microsecond=0).isoformat(),"page[limit]":50}
    headers={"x-api-key":os.environ["MBTA_API_KEY"]} if os.getenv("MBTA_API_KEY") else None
    data=await request_json("mbta",f"{MBTA_BASE}/alerts",params,headers=headers)
    return (data or {}).get("data",[])

def round_trip_plan(route_id: str, origin: str, destination: str, out: tuple[datetime, datetime], back: tuple[datetime, datetime],
                    last: tuple[datetime, datetime], last_of_night: bool, live: bool, start: datetime, walks: tuple[int, int],
                    label: str | None = None, station_id: str | None = None, return_direction: int | None = None) -> dict[str, Any]:
    """One shape for live and demo plans: Boston line info, both legs, the latest train back, and door-to-door minutes
    (setting out at start: walk to the stop, wait, ride, walk to the venue)."""
    total_min = math.ceil((out[1] - start).total_seconds() / 60) + walks[1]
    line = mbta_line(route_id)
    def leg(a: str, b: str, times: tuple[datetime, datetime]) -> dict[str, Any]:
        return {"from_stop": a, "to_stop": b, "route": route_id, "line": line, "depart_at": times[0].isoformat(), "arrive_at": times[1].isoformat()}
    return {"reachable": True, "reach_value": 1.0 if live else 0.5, "method": "predicted_round_trip" if live else "scheduled_round_trip",
            "line": line, "outbound": leg(origin, destination, out), "return": {**leg(destination, origin, back), "before_last_service": True},
            "total_min": total_min, "walk_to_stop_min": walks[0], "walk_from_stop_min": walks[1],
            # last_of_night: the search window reached the end of the MBTA service day, so this really is the last train back.
            "last_return": {**leg(destination, origin, last), "last_of_night": last_of_night, "from_stop_id": station_id, "direction_id": return_direction},
            "label": label or ("Live departure and scheduled return" if live else "Scheduled round trip; prediction unavailable")}

# Subway transfer stations (parent stops). Routes are looked up live, so branch changes don't need code edits.
TRANSFER_HUBS = {"place-pktrm": "Park Street", "place-dwnxg": "Downtown Crossing", "place-state": "State",
                 "place-gover": "Government Center", "place-haecl": "Haymarket", "place-north": "North Station"}
TRANSFER_MIN = timedelta(minutes=3)  # time to change platforms
BLOCKING_EFFECTS = {"NO_SERVICE", "SUSPENSION"}

async def route_blocked(route_id: str, stop_ids: tuple[str, ...], at: datetime) -> bool:
    """True if an alert stops the route (no service or a suspension) at any of the stops at that time."""
    alerts = await asyncio.gather(*(mbta_route_alerts(sid, route_id, at) for sid in stop_ids))
    return any(a.get("attributes", {}).get("effect") in BLOCKING_EFFECTS for group in alerts for a in group)

async def find_leg(a: str, b: str, route_id: str, earliest: datetime, latest: datetime) -> tuple[datetime, datetime, int, str] | None:
    """Earliest-arriving trip on one route from stop a (leaving at/after earliest) to stop b (arriving by latest):
    (depart, arrive, direction, trip_id). Same trip at both stops, in time order."""
    for direction in (0, 1):
        at_a, at_b = await asyncio.gather(mbta_schedules(a, route_id, direction, earliest, latest),
                                          mbta_schedules(b, route_id, direction, earliest, latest))
        deps = {tid: t for x in at_a if (tid := _resource_trip_id(x)) and (t := _event_time(x, "departure"))}
        arrs = {tid: t for x in at_b if (tid := _resource_trip_id(x)) and (t := _event_time(x, "arrival"))}
        trips = [(arrs[tid], deps[tid], tid) for tid in deps if tid in arrs and earliest <= deps[tid] < arrs[tid] <= latest]
        if trips:
            arrive, depart, tid = min(trips)
            return depart, arrive, direction, tid
    return None

async def transfer_round_trip(q: QueryInput, venue: dict[str, Any], origin_stops: list[dict[str, Any]],
                              venue_stops: list[dict[str, Any]], routes_by_stop: dict[str, set[str]],
                              depart: datetime, return_after: datetime, return_before: datetime, last_of_night: bool) -> dict[str, Any] | None:
    """One change between two subway lines at a transfer station, there and back. Only the single best candidate is tried
    (about 16 MBTA calls), and only when no direct line works."""
    hub_ids = list(TRANSFER_HUBS)
    hub_routes = dict(zip(hub_ids, await asyncio.gather(*(mbta_routes_at(h) for h in hub_ids))))
    best = None
    for origin in origin_stops:
        for destination in venue_stops:
            for a in routes_by_stop.get(origin["id"], set()):
                for b in routes_by_stop.get(destination["id"], set()):
                    if a == b or mbta_line(a)["mode"] != "subway" or mbta_line(b)["mode"] != "subway":
                        continue
                    for hub in hub_ids:
                        if a in hub_routes[hub] and b in hub_routes[hub] and hub not in (origin["id"], destination["id"]):
                            rank = origin["distance_m"] + destination["distance_m"]
                            if best is None or rank < best[0]:
                                best = (rank, origin, destination, a, b, hub)
    if best is None:
        return None
    _, origin, destination, a, b, hub = best
    walk_to = walk_estimate_minutes(q.lat, q.lng, origin["lat"], origin["lng"])
    walk_from = walk_estimate_minutes(destination["lat"], destination["lng"], venue["lat"], venue["lng"])
    catchable = depart + timedelta(minutes=walk_to)
    if any(await asyncio.gather(route_blocked(a, (origin["id"], hub), catchable), route_blocked(b, (hub, destination["id"]), catchable),
                                route_blocked(b, (destination["id"], hub), return_after), route_blocked(a, (hub, origin["id"]), return_after))):
        return None  # either line blocked going out or on the way home
    leg1 = await find_leg(origin["id"], hub, a, catchable, depart + timedelta(minutes=90))
    leg2 = leg1 and await find_leg(hub, destination["id"], b, leg1[1] + TRANSFER_MIN, leg1[1] + timedelta(minutes=60))
    back1 = leg2 and await find_leg(destination["id"], hub, b, return_after, return_before)
    back2 = back1 and await find_leg(hub, origin["id"], a, back1[1] + TRANSFER_MIN, return_before)
    if not back2:
        return None
    live = bool(await mbta_predictions(origin["id"], a, leg1[2]) & {leg1[3]})
    line_a, line_b, hub_name = mbta_line(a), mbta_line(b), TRANSFER_HUBS[hub]
    total_min = math.ceil((leg2[1] - depart).total_seconds() / 60) + walk_from
    def leg(frm: str, to: str, start: datetime, end: datetime, first: dict, second: dict) -> dict[str, Any]:
        return {"from_stop": frm, "to_stop": to, "route": first["id"], "line": first, "depart_at": start.isoformat(), "arrive_at": end.isoformat(),
                "transfer": {"at": hub_name, "line": second}}
    # shortcut: no "latest train back" for transfers (only the first return chain is searched); add a later-chain search if wanted.
    back = leg(destination["name"], origin["name"], back1[0], back2[1], line_b, line_a)
    return {"reachable": True, "reach_value": 1.0 if live else 0.5, "method": "predicted_round_trip" if live else "scheduled_round_trip",
            "line": line_a, "outbound": leg(origin["name"], destination["name"], leg1[0], leg2[1], line_a, line_b),
            "return": {**back, "before_last_service": True}, "last_return": None,
            "total_min": total_min, "walk_to_stop_min": walk_to, "walk_from_stop_min": walk_from,
            "label": f"{line_a['name']} → {line_b['name']}, change at {hub_name}" + (" (live departure)" if live else " (scheduled)")}

NO_TRANSIT = {"reachable": False, "reach_value": 0.5, "method": "walking_fallback", "outbound": None, "return": None}

def demo_round_trip(q: QueryInput, venue: dict[str, Any]) -> dict[str, Any]:
    """A demo-mode round trip from DEMO_TRANSIT, with the same rules (MIN_STAY, last train) and shape as a live plan."""
    trip = DEMO_TRANSIT.get(venue["id"])
    if not trip:
        return {**NO_TRANSIT, "label": "Demo transit fixtures; walking estimate used"}
    origin, destination, route_id, ride, (hour, minute), walk_to, walk_from = trip
    service_end = mbta_service_end(q.time)
    last_depart = service_end.replace(hour=hour, minute=minute)  # service_end is 03:00 the next morning
    out_depart = q.time.astimezone(timezone.utc) + timedelta(minutes=walk_to + 3)  # walk to the stop, then a short wait
    back_depart = out_depart + MIN_STAY
    if back_depart > last_depart:
        return {**NO_TRANSIT, "label": "Demo transit fixture: past the last train back"}
    minutes = timedelta(minutes=ride)
    return round_trip_plan(route_id, origin, destination, (out_depart, out_depart + minutes), (back_depart, back_depart + minutes),
                           (last_depart, last_depart + minutes), True, False, q.time, (walk_to, walk_from),
                           "Demo transit fixture: scheduled round trip")

async def assess_mbta_round_trip(q: QueryInput, venue: dict[str, Any], origin_stops: list[dict[str, Any]]) -> dict[str, Any]:
    """A T round trip to the venue and back the same night, or a NO_TRANSIT plan.
    One attempt per route serving both ends, at its closest stop pair: subway first, then by distance, at most
    MBTA_MAX_ROUTE_TRIES. An outbound train is a trip
    ID that leaves the origin stop and later arrives at the venue's stop; the return uses the opposite direction, leaves at
    least MIN_STAY after setting out, and runs before the service day ends. If no single line works, one transfer is tried."""
    if config.DEMO:
        return demo_round_trip(q, venue)
    if not origin_stops:
        return {**NO_TRANSIT, "label": "No MBTA stop near you; walking estimate used"}
    venue_stops = await mbta_nearby_stops(venue["lat"], venue["lng"])
    if not origin_stops or not venue_stops:
        return {**NO_TRANSIT, "label": "No nearby MBTA stop pair; walking fallback"}
    stop_ids = list(dict.fromkeys(s["id"] for s in origin_stops + venue_stops))
    route_results = await asyncio.gather(*(mbta_routes_at(sid) for sid in stop_ids))
    routes_by_stop = dict(zip(stop_ids, route_results))
    depart = q.time.astimezone(timezone.utc)
    return_after = depart + MIN_STAY
    # Never plan a ride home on the next morning's first trains: stop at the end of this service day.
    service_end = mbta_service_end(q.time).astimezone(timezone.utc)
    return_before = min(depart + timedelta(hours=8), service_end)
    last_of_night = return_before >= service_end
    # One attempt per route, at its closest stop pair, subway lines first.
    best: dict[str, tuple[tuple[int, float], dict[str, Any], dict[str, Any]]] = {}
    for origin in origin_stops:
        for destination in venue_stops:
            for route_id in routes_by_stop.get(origin["id"], set()) & routes_by_stop.get(destination["id"], set()):
                rank = (MODE_RANK[mbta_line(route_id)["mode"]], origin["distance_m"] + destination["distance_m"])
                if route_id not in best or rank < best[route_id][0]:
                    best[route_id] = (rank, origin, destination)
    options = sorted(best.items(), key=lambda item: item[1][0])[:MBTA_MAX_ROUTE_TRIES]
    for route_id, (_, origin, destination) in options:
        walk_to = walk_estimate_minutes(q.lat, q.lng, origin["lat"], origin["lng"])
        walk_from = walk_estimate_minutes(destination["lat"], destination["lng"], venue["lat"], venue["lng"])
        catchable = depart + timedelta(minutes=walk_to)  # you have to walk to the stop before the train leaves
        if any(await asyncio.gather(route_blocked(route_id, (origin["id"], destination["id"]), catchable),
                                    route_blocked(route_id, (destination["id"], origin["id"]), return_after))):
            continue  # blocked going out, or on the way home (e.g. an evening suspension)
        # A valid leg must be the same trip at both ends, in the correct time order.
        for direction in (0, 1):
            out_a, out_b = await asyncio.gather(
                mbta_schedules(origin["id"], route_id, direction, depart, depart + timedelta(minutes=75)),
                mbta_schedules(destination["id"], route_id, direction, depart, depart + timedelta(minutes=75)),
            )
            origin_trips = { _resource_trip_id(x): _event_time(x,"departure") for x in out_a if _resource_trip_id(x) }
            destination_trips = { _resource_trip_id(x): _event_time(x,"arrival") for x in out_b if _resource_trip_id(x) }
            outbound_ids = {tid for tid, t in origin_trips.items() if t and t >= catchable and tid in destination_trips and destination_trips[tid] and t < destination_trips[tid] <= depart+timedelta(minutes=75)}
            if not outbound_ids:
                continue
            return_direction = 1 - direction
            if return_after >= return_before:
                continue
            ret_a, ret_b = await asyncio.gather(
                mbta_schedules(destination["id"], route_id, return_direction, return_after, return_before),
                mbta_schedules(origin["id"], route_id, return_direction, return_after, return_before),
            )
            venue_trips = {_resource_trip_id(x): _event_time(x,"departure") for x in ret_a if _resource_trip_id(x)}
            home_trips = {_resource_trip_id(x): _event_time(x,"arrival") for x in ret_b if _resource_trip_id(x)}
            return_ids = {tid for tid, t in venue_trips.items() if t and return_after <= t < return_before and tid in home_trips and home_trips[tid] and t < home_trips[tid]}
            if return_ids:
                predicted_out = await mbta_predictions(origin["id"], route_id, direction)
                live_confirmed = bool(predicted_out & outbound_ids)  # the return is beyond prediction range; it is schedule-confirmed
                out_id = min(outbound_ids, key=destination_trips.__getitem__)  # earliest arrival
                ret_id = min(return_ids, key=venue_trips.__getitem__)
                last_id = max(return_ids, key=venue_trips.__getitem__)
                return round_trip_plan(route_id, origin["name"], destination["name"],
                                       (origin_trips[out_id], destination_trips[out_id]), (venue_trips[ret_id], home_trips[ret_id]),
                                       (venue_trips[last_id], home_trips[last_id]), last_of_night, live_confirmed,
                                       depart, (walk_to, walk_from), station_id=destination["id"], return_direction=return_direction)
    # No single line works: try one change between subway lines.
    plan = await transfer_round_trip(q, venue, origin_stops, venue_stops, routes_by_stop, depart, return_after, return_before, last_of_night)
    return plan or {**NO_TRANSIT, "label": "No matching scheduled round trip; walking fallback"}
