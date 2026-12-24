"""Venue candidates and their shape: Google Places, the OSM backup, opening hours, category matching, ORS walking
routes, and the demo fixtures.
"""
from __future__ import annotations
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo
from app import config
from app.config import HEALTH, ROOT, now_iso
from app.geo import haversine, walk_estimate_minutes
from app.models import QueryInput
from app.upstream import request_json

FIXTURES = [
 {"id":"demo-tatte","name":"Tatte Bakery & Cafe","lat":42.3548,"lng":-71.0601,"address":"1 Boston Wharf Rd, Boston","categories":["cafe","bakery"],"price_level":2,"rating":4.4,"review_count":820,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"indoor","walk_min":8,"source_refs":[{"source":"google_places","external_id":"demo-tatte"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":7},
 {"id":"demo-tatte-2","name":"Thinking Cup","lat":42.3552,"lng":-71.0620,"address":"236 Hanover St, Boston","categories":["cafe","dessert"],"price_level":2,"rating":4.3,"review_count":410,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"indoor","walk_min":12,"source_refs":[{"source":"google_places","external_id":"demo-thinking-cup"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":4},
 {"id":"demo-pizza","name":"Regina Pizzeria","lat":42.3654,"lng":-71.0568,"address":"11 1/2 Thacher St, Boston","categories":["pizza","restaurant"],"price_level":2,"rating":4.5,"review_count":1600,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"indoor","walk_min":19,"source_refs":[{"source":"google_places","external_id":"demo-regina"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":3},
 {"id":"demo-noodle","name":"Pho Pasteur","lat":42.3512,"lng":-71.0629,"address":"682 Washington St, Boston","categories":["vietnamese","noodles"],"price_level":1,"rating":4.1,"review_count":980,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"indoor","walk_min":14,"source_refs":[{"source":"google_places","external_id":"demo-pho"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":8},
 {"id":"demo-public-garden","name":"Boston Public Garden","lat":42.3540,"lng":-71.0700,"address":"4 Charles St, Boston","categories":["park","outdoors"],"price_level":1,"rating":4.8,"review_count":5200,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"outdoor","walk_min":10,"source_refs":[{"source":"google_places","external_id":"demo-garden"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":10},
 {"id":"demo-restaurant","name":"Union Oyster House","lat":42.3610,"lng":-71.0562,"address":"41 Union St, Boston","categories":["seafood","restaurant"],"price_level":3,"rating":4.2,"review_count":2100,"open_hours":{"status_at_requested_time":"closed"},"indoor_outdoor":"indoor","walk_min":17,"source_refs":[{"source":"google_places","external_id":"demo-union"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":2},
 {"id":"demo-pinocchios","name":"Pinocchio's Pizza & Subs","lat":42.3721,"lng":-71.1206,"address":"74 Winthrop St, Cambridge","categories":["pizza","restaurant"],"price_level":1,"rating":4.5,"review_count":1300,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"indoor","walk_min":72,"source_refs":[{"source":"google_places","external_id":"demo-pinocchios"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":6},
 {"id":"demo-eventide","name":"Eventide Fenway","lat":42.3448,"lng":-71.0995,"address":"1321 Boylston St, Boston","categories":["seafood","restaurant"],"price_level":2,"rating":4.4,"review_count":900,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"indoor","walk_min":46,"source_refs":[{"source":"google_places","external_id":"demo-eventide"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":5},
 {"id":"demo-earls","name":"Earls Kitchen + Bar Assembly Row","lat":42.3925,"lng":-71.0790,"address":"450 Artisan Way, Somerville","categories":["restaurant","bar"],"price_level":2,"rating":4.3,"review_count":2500,"open_hours":{"status_at_requested_time":"open"},"indoor_outdoor":"indoor","walk_min":61,"source_refs":[{"source":"google_places","external_id":"demo-earls"}],"attributions":[{"source":"google_places","text":"Demo venue data · Google Places attribution required in live mode","translate_no":True}],"momentum_delta":3},
]

# Prefer cuisine-specific restaurant tags over a bare "restaurant" when the request is clear.
CATEGORIES = [
    "noodles", "pizza", "sushi", "seafood", "italian", "mexican", "chinese", "thai", "indian",
    "japanese", "vietnamese", "korean", "mediterranean", "steak", "bbq", "hamburger", "brunch",
    "breakfast", "cafe", "park", "bar", "night_club", "restaurant",
]

# Cuisine slugs that should satisfy a generic "restaurant" search / indoor food place.
RESTAURANT_CUISINES = {
    "noodles", "pizza", "sushi", "seafood", "italian", "mexican", "chinese", "thai", "indian",
    "japanese", "vietnamese", "korean", "mediterranean", "steak", "bbq", "hamburger", "brunch",
    "breakfast", "diner", "vegan", "vegetarian", "french", "american",
}

# Google Places type → short category slug used for cards, filters, and taste overlap.
GOOGLE_TYPE_SLUGS = {
    "seafood_restaurant": "seafood", "sushi_restaurant": "sushi", "ramen_restaurant": "noodles",
    "vietnamese_restaurant": "vietnamese", "italian_restaurant": "italian", "mexican_restaurant": "mexican",
    "chinese_restaurant": "chinese", "thai_restaurant": "thai", "indian_restaurant": "indian",
    "japanese_restaurant": "japanese", "korean_restaurant": "korean", "american_restaurant": "american",
    "mediterranean_restaurant": "mediterranean", "greek_restaurant": "mediterranean",
    "french_restaurant": "french", "steak_house": "steak", "barbecue_restaurant": "bbq",
    "hamburger_restaurant": "hamburger", "pizza_restaurant": "pizza", "breakfast_restaurant": "breakfast",
    "brunch_restaurant": "brunch", "vegan_restaurant": "vegan", "vegetarian_restaurant": "vegetarian",
    "diner": "diner", "fast_food_restaurant": "restaurant", "fine_dining_restaurant": "restaurant",
    "restaurant": "restaurant", "cafe": "cafe", "coffee_shop": "cafe", "bakery": "cafe",
    "bar": "bar", "wine_bar": "bar", "pub": "bar", "night_club": "night_club",
    "park": "park", "national_park": "park", "dog_park": "park",
}
_GENERIC_PLACE_TYPES = {
    "point_of_interest", "establishment", "food", "store", "geocode", "premise", "street_address",
    "route", "political", "locality", "sublocality", "neighborhood", "tourist_attraction",
}

def normalize_place_categories(types: list[Any] | None, primary_type: str | None = None) -> list[str]:
    """Prefer cuisine-specific Google types over bare restaurant / noise types for display and taste."""
    ordered: list[str] = []
    seen: set[str] = set()

    def add(raw: Any) -> None:
        if raw is None:
            return
        key = str(raw).casefold().strip()
        if not key or key in _GENERIC_PLACE_TYPES:
            return
        slug = GOOGLE_TYPE_SLUGS.get(key)
        if slug is None:
            if key.endswith("_restaurant"):
                slug = key.removesuffix("_restaurant") or "restaurant"
            elif key in RESTAURANT_CUISINES or key in CATEGORIES:
                slug = key
            else:
                return
        if slug not in seen:
            seen.add(slug)
            ordered.append(slug)

    add(primary_type)
    for t in types or []:
        add(t)
    if not ordered:
        return ["restaurant"] if primary_type or types else []
    # Put specific cuisine ahead of a bare restaurant tag when both appear.
    specific = [c for c in ordered if c != "restaurant"]
    if "restaurant" in ordered:
        return [*specific, "restaurant"] if specific else ["restaurant"]
    return ordered

def matches_category(venue: dict[str, Any], wanted: str | None) -> bool:
    """Whether a venue fits the requested category. Loose on purpose: Google and OSM label the same place differently, so
    related tags count and, for cuisines, so does the name."""
    if not wanted:
        return True
    categories=[str(c).casefold() for c in venue.get("categories", [])]
    # Google often tags a ramen or pizza shop only as "restaurant", so a cuisine word in the name counts too (whole words).
    name=str(venue.get("name","")).casefold()
    def named(*words: str) -> bool:
        return any(re.search(rf"\b{re.escape(w)}", name) for w in words)
    if wanted == "noodles":
        return any("ramen" in c or "noodle" in c or c in ("japanese", "vietnamese") for c in categories) or named("ramen", "noodle") or bool(re.search(r"\b(pho|udon)\b", name))
    if wanted == "pizza":
        return any("pizza" in c for c in categories) or named("pizz")
    if wanted == "cafe":
        return any("cafe" in c or "coffee" in c or "bakery" in c for c in categories)
    if wanted == "park":
        return any("park" in c or "garden" in c for c in categories)
    if wanted == "restaurant":
        return any(
            c == "restaurant" or c in RESTAURANT_CUISINES or c.endswith("_restaurant") or "restaurant" in c
            for c in categories
        )
    if wanted in RESTAURANT_CUISINES:
        return any(wanted in c or c == wanted for c in categories) or named(wanted)
    return wanted in categories

def _period_datetime(point: dict[str, Any], zone: ZoneInfo, reference: datetime) -> datetime | None:
    """One Google opening-hours point as a datetime: a dated point (Places API New) or a weekday point placed in the
    week of reference."""
    if not point:
        return None
    day = point.get("date")
    hour, minute = int(point.get("hour", 0)), int(point.get("minute", 0))
    if day:
        try:
            if isinstance(day, dict):  # Places API (New) sends {"year","month","day"}
                return datetime(int(day["year"]), int(day["month"]), int(day["day"]), hour, minute, tzinfo=zone)
            return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00").replace(tzinfo=zone)
        except (ValueError, KeyError, TypeError):
            return None
    # Regular weekly periods use Google weekday numbering (Sunday=0).
    if "day" in point:
        google_day = int(point["day"])
        python_day = (google_day + 6) % 7
        offset = (python_day - reference.weekday()) % 7
        date = reference.date() + timedelta(days=offset)
        return datetime.combine(date, datetime.min.time(), zone).replace(hour=hour, minute=minute)
    return None

def opening_at(hours: dict[str, Any] | None, requested: datetime, timezone_id: str | None) -> str:
    """'open', 'closed' or 'unknown' for Google opening hours at the requested time. Handles hours past midnight, and keeps
    'unknown' apart from 'closed' so missing data never hides a venue as closed."""
    if not hours:
        return "unknown"
    try:
        zone = ZoneInfo(timezone_id or "America/New_York")
    except Exception:
        zone = ZoneInfo("America/New_York")
    target = requested.astimezone(zone)
    periods = hours.get("periods")
    if periods is None:
        return "unknown"
    for period in periods:
        opening = period.get("open", {})
        closing = period.get("close", {})
        if opening.get("date"):
            opened = _period_datetime(opening, zone, target)
            occurrences = [opened] if opened else []
        elif "day" in opening:
            wanted_day = (int(opening["day"]) + 6) % 7
            occurrences = []
            for offset in range(-1, 8):
                date = target.date() + timedelta(days=offset)
                if date.weekday() == wanted_day:
                    occurrences.append(datetime.combine(date, datetime.min.time(), zone).replace(hour=int(opening.get("hour", 0)), minute=int(opening.get("minute", 0))))
        else:
            occurrences = []
        for opened in occurrences:
            if opened is None:
                continue
            if not closing:
                return "open"
            if closing.get("date"):
                closed = _period_datetime(closing, zone, target)
            elif "day" in closing:
                close_day = (int(closing["day"]) + 6) % 7
                close_date = opened.date() + timedelta(days=(close_day - opened.weekday()) % 7)
                closed = datetime.combine(close_date, datetime.min.time(), zone).replace(hour=int(closing.get("hour", 0)), minute=int(closing.get("minute", 0)))
            else:
                closed = None
            if closed is None:
                continue
            if closed <= opened:
                closed += timedelta(days=1)
            if opened <= target < closed:
                return "open"
    # Empty current periods means explicitly closed; unparseable non-empty periods means unknown.
    if not periods:
        return "closed"
    parsed_any = any(p.get("open", {}).get("date") or "day" in p.get("open", {}) for p in periods)
    return "closed" if parsed_any else "unknown"

ORS_MATRIX_URL = "https://api.openrouteservice.org/v2/matrix/foot-walking"

async def routed_walk_minutes(lat: float, lng: float, venues: list[dict[str, Any]]) -> list[int | None] | None:
    """Street-routed walking minutes from the origin to each venue (None where ORS finds no route); None if unavailable."""
    key = os.getenv("ORS_API_KEY")
    if config.DEMO:
        HEALTH["routing"].update(status="demo", detail="Fixture walk times")
        return None
    if not venues:
        return None
    if not key:
        HEALTH["routing"].update(status="disabled", detail="ORS_API_KEY is not configured")
        return None
    # ORS takes [lng, lat]; one matrix call covers every candidate. Not cached: the response echoes the coordinates.
    locations = [[round(lng, 4), round(lat, 4)]] + [[v["lng"], v["lat"]] for v in venues]
    body = {"locations": locations, "sources": [0], "destinations": list(range(1, len(locations))), "metrics": ["duration"]}
    data = await request_json("routing", ORS_MATRIX_URL, headers={"Authorization": key}, method="POST", json_body=body)
    try:
        row = data["durations"][0]
    except (TypeError, KeyError, IndexError):
        return None
    if len(row) != len(venues):
        return None
    return [None if d is None else max(1, math.ceil(d / 60)) for d in row]

def routable(venue: dict[str, Any]) -> bool:
    """Only venues with known, non-Google sources may go to OpenRouteService (Maps ToS 3.2.3(a),(c)); unknown origin fails closed."""
    refs = venue.get("source_refs") or []
    return bool(refs) and not any(r.get("source") == "google_places" for r in refs)

OSM_SNAPSHOT = ROOT / "backend" / "data" / "osm_venues.json"  # refreshed by scripts/refresh_osm_snapshot.py
OSM_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]

def parse_osm_hours(spec: str | None) -> dict[int, list[tuple[int, int]]] | None:
    """Common OSM opening_hours forms → {weekday: [(start_min, end_min)]}; end may pass 1440 (after midnight).
    Supports '24/7', 'Mo-Fr 11:00-22:00; Sa,Su 10:00-02:00', 'Su off'. Anything else (PH, months, comments) → None = unknown."""
    if not spec:
        return None
    spec = re.sub(r"\s*,\s*", ",", spec.strip())  # "11:00-14:00, 17:00-22:00" is common in OSM
    if spec == "24/7":
        return {d: [(0, 1440)] for d in range(7)}
    week: dict[int, list[tuple[int, int]]] = {d: [] for d in range(7)}
    for rule in filter(None, (r.strip() for r in spec.split(";"))):
        m = re.fullmatch(r"(?:([A-Z][a-z](?:-[A-Z][a-z])?(?:,[A-Z][a-z](?:-[A-Z][a-z])?)*)\s+)?(off|closed|\d\d:\d\d-\d\d:\d\d(?:,\d\d:\d\d-\d\d:\d\d)*)", rule)
        if not m:
            return None
        days: set[int] = set()
        for part in (m.group(1) or "Mo-Su").split(","):
            ends = part.split("-")
            if any(e not in OSM_DAYS for e in ends):
                return None  # PH, SH, etc.
            a, b = OSM_DAYS.index(ends[0]), OSM_DAYS.index(ends[-1])
            days.update(range(a, b + 1) if a <= b else [*range(a, 7), *range(0, b + 1)])  # Su-Th wraps
        spans = []
        if m.group(2) not in ("off", "closed"):
            for span in m.group(2).split(","):
                (h1, m1), (h2, m2) = (map(int, t.split(":")) for t in span.split("-"))
                if h1 > 24 or h2 > 48 or m1 > 59 or m2 > 59:
                    return None
                start, end = h1 * 60 + m1, h2 * 60 + m2
                spans.append((start, end + 1440 if end <= start else end))  # 18:00-02:00 runs past midnight
        for d in days:
            week[d] = spans  # a later rule replaces earlier ones for its days
    return week

def osm_open_at(spec: str | None, when: datetime) -> str:
    """'open', 'closed' or 'unknown' for an OSM opening_hours string; yesterday's spans count too (bars open past midnight)."""
    week = parse_osm_hours(spec)
    if week is None:
        return "unknown"
    local = when.astimezone(ZoneInfo("America/New_York"))
    minute, day = local.hour * 60 + local.minute, local.weekday()
    today = any(a <= minute < b for a, b in week[day])
    from_yesterday = any(b > 1440 and minute < b - 1440 for _, b in week[(day - 1) % 7])
    return "open" if today or from_yesterday else "closed"

_OSM_CACHE: dict[str, Any] = {}

def load_osm_snapshot() -> dict[str, Any] | None:
    """The parsed snapshot, re-read only when the file changes (it is a few MB; parsing per request would block the loop)."""
    try:
        mtime = OSM_SNAPSHOT.stat().st_mtime
        if _OSM_CACHE.get("mtime") != mtime:
            snap = json.loads(OSM_SNAPSHOT.read_text())
            snap["generated"] = datetime.fromisoformat(snap["generated_at"])
            if not isinstance(snap["venues"], list):
                raise ValueError("venues must be a list")
            _OSM_CACHE.update(mtime=mtime, snap=snap)
        return _OSM_CACHE["snap"]
    except (OSError, ValueError, KeyError, TypeError):
        return None

def osm_candidates(q: QueryInput, category: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Backup venues from the bundled OSM snapshot (no key, no live call): the nearest named places within 5 km
    that are open at the requested time and match the category; only those count toward the limit."""
    snap = load_osm_snapshot()
    if snap is None:
        HEALTH["overpass"].update(status="disabled", detail="No usable OSM snapshot; run scripts/refresh_osm_snapshot.py")
        return []
    generated = snap["generated"]
    HEALTH["overpass"].update(status="cached", last_success_at=generated.isoformat(), checked_at=now_iso(),
                              cache_age_s=round((datetime.now(timezone.utc) - generated).total_seconds()),
                              detail="Bundled OSM snapshot (backup while Google Places is unavailable)")
    return normalize_osm_candidates(q, snap["venues"], category, limit)

def normalize_osm_candidates(q: QueryInput, venues: list[dict[str, Any]], category: str | None = None,
                             limit: int = 20) -> list[dict[str, Any]]:
    """OSM places (snapshot or Neon catalog) in the same shape as Google venues: nearest first, within 5 km, open at the
    requested time and in the category. Price and rating are None because OSM has neither; the card says so."""
    near = sorted(((haversine(q.lat, q.lng, v["lat"], v["lng"]), v) for v in venues), key=lambda x: x[0])
    out = []
    for distance, v in near:
        if distance > 5000 or len(out) >= limit:
            break
        if osm_open_at(v.get("opening_hours"), q.time) != "open":
            continue
        raw = v.get("amenity") or v.get("leisure") or v.get("tourism") or "venue"
        kind = {"nightclub": "night_club"}.get(raw, raw)  # match Google type names
        cuisine = [c.strip() for c in (v.get("cuisine") or "").split(";") if c.strip()]
        categories = [kind, *(["bar"] if kind == "pub" else []), *cuisine]  # a "bar" search should include pubs
        if not matches_category({"categories": categories}, category):
            continue
        address = v.get("address") or " ".join(x for x in (v.get("addr:housenumber"), v.get("addr:street")) if x) or None
        out.append({"id": f"osm-{v['osm'].replace('/', '-')}", "name": v["name"], "lat": v["lat"], "lng": v["lng"], "address": address,
                    "categories": categories, "price_level": None, "rating": None, "review_count": None,
                    "open_hours": {"status_at_requested_time": "open", "periods": None,
                                   "timezone": "America/New_York", "source": "overpass"},
                    "indoor_outdoor": "outdoor" if kind == "park" else "indoor",
                    "walk_min": walk_estimate_minutes(q.lat, q.lng, v["lat"], v["lng"]), "walk_method": "straight_line_estimate",
                    "source_refs": [{"source": "overpass", "external_id": v["osm"], "url": f"https://www.openstreetmap.org/{v['osm']}"}],
                    "attributions": [{"source": "overpass", "text": "© OpenStreetMap contributors", "url": "https://www.openstreetmap.org/copyright"}],
                    "momentum_delta": None, "momentum_meta": {"method": "unavailable", "label": None, "missing_reason": "no_velocity_data"}})
    return out

# Words Google Text Search understands better than our category ids.
PLACES_TEXT_QUERY = {"noodles": "ramen noodles", "bbq": "barbecue", "hamburger": "burgers", "steak": "steakhouse", "night_club": "night club"}

async def live_candidates(q: QueryInput, category: str | None = None) -> tuple[list[dict[str,Any]],bool]:
    """Venues from Google Places (fixtures in demo mode), converted to the app's venue shape so nothing downstream sees
    Google's format. A category other than restaurant uses Text Search; otherwise Nearby Search. The bool is always False."""
    key=os.getenv("GOOGLE_MAPS_API_KEY")
    if config.DEMO: return [dict(v) for v in FIXTURES], False
    if not key:
        HEALTH["google_places"].update(status="disabled", detail="GOOGLE_MAPS_API_KEY is not configured")
        return [], False
    # A specific category asks Google for it directly; a nearby search returns only the 20 most prominent places of any
    # kind, which rarely include e.g. a pizza place, so filtering those afterwards found nothing.
    if category and category != "restaurant":
        url="https://places.googleapis.com/v1/places:searchText"
        body={"textQuery":PLACES_TEXT_QUERY.get(category,category),"locationBias":{"circle":{"center":{"latitude":q.lat,"longitude":q.lng},"radius":5000.0}},"pageSize":20}
    else:
        url="https://places.googleapis.com/v1/places:searchNearby"
        body={"locationRestriction":{"circle":{"center":{"latitude":q.lat,"longitude":q.lng},"radius":5000}},"maxResultCount":20,"includedTypes":["restaurant","cafe","bar","night_club","park"]}
    try:
        data=await request_json("google_places",url,{},headers={"X-Goog-Api-Key":key,"X-Goog-FieldMask":"places.id,places.displayName,places.location,places.formattedAddress,places.rating,places.userRatingCount,places.priceLevel,places.currentOpeningHours,places.regularOpeningHours,places.primaryType,places.types,places.googleMapsUri,places.timeZone,places.attributions"},method="POST",json_body=body)
        if data is None:
            return [], False
        result=[]
        for p in data.get("places",[]):
            loc=p.get("location",{}); pl=p.get("priceLevel"); price={"PRICE_LEVEL_FREE":1,"PRICE_LEVEL_INEXPENSIVE":1,"PRICE_LEVEL_MODERATE":2,"PRICE_LEVEL_EXPENSIVE":3,"PRICE_LEVEL_VERY_EXPENSIVE":3}.get(pl)
            latitude, longitude=loc.get("latitude"),loc.get("longitude")
            if latitude is None or longitude is None: continue
            if haversine(q.lat,q.lng,latitude,longitude)>5000: continue  # text search only biases toward the area
            hours=p.get("currentOpeningHours") or p.get("regularOpeningHours")
            tz=p.get("timeZone",{}).get("id") if isinstance(p.get("timeZone"),dict) else None
            types=p.get("types",[])
            primary=p.get("primaryType")
            categories=normalize_place_categories(types, primary)
            place_types=[str(t).casefold() for t in ([primary] if primary else []) + list(types)]
            if any("park" in t or "garden" in t for t in place_types):
                indoor_outdoor="outdoor"
            elif any(any(word in t for word in ("restaurant","cafe","bakery","bar","night_club","food")) for t in place_types) or any(c in RESTAURANT_CUISINES for c in categories):
                indoor_outdoor="indoor"
            else:
                indoor_outdoor="unknown"
            delta, velocity_meta=None,{"method":"unavailable","label":None,"missing_reason":"google_review_velocity_not_persisted_for_provider_compliance"}
            provider_attrs=[{"source":"google_places","text":"Google Maps","url":"https://maps.google.com","required_logo":"Google Maps","translate_no":True}]
            for attr in p.get("attributions",[]):
                if attr.get("provider"):
                    provider_attrs.append({"source":"google_places","text":attr["provider"],"url":attr.get("providerUri")})
            result.append({"id":p.get("id",str(uuid4())),"name":p.get("displayName",{}).get("text","Venue"),"lat":latitude,"lng":longitude,"address":p.get("formattedAddress"),"categories":categories or ["venue"],"price_level":price,"rating":p.get("rating"),"review_count":p.get("userRatingCount"),"open_hours":{"status_at_requested_time":opening_at(hours,q.time,tz),"periods":(hours or {}).get("periods"),"timezone":tz},"indoor_outdoor":indoor_outdoor,"walk_min":walk_estimate_minutes(q.lat,q.lng,latitude,longitude),"walk_method":"straight_line_estimate","source_refs":[{"source":"google_places","external_id":p.get("id"),"url":p.get("googleMapsUri")}],"attributions":provider_attrs,"momentum_delta":delta,"momentum_meta":velocity_meta})
        return result, False
    except Exception:
        HEALTH["google_places"].update(status="disabled",detail="Google Places unavailable")
        return [], False
