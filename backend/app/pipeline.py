"""The search pipeline: from a validated QueryInput to the ranked, explained recommendations.
"""
from __future__ import annotations
import statistics
import asyncio
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo
from app.neon import catalog_places, persist_recommendation_run
from app import reliability
from app import config
from app.config import HEALTH, SCORING, envelope, now_iso
from app.gemini import explanation_facts, parse_query_text
from app.geo import haversine
from app.mbta import assess_mbta_round_trip, mbta_nearby_stops, transit_summary
from app.models import QueryInput
from app.places import live_candidates, matches_category, normalize_osm_candidates, osm_candidates, routable, routed_walk_minutes
from app.scoring import reach_for, score_venue
from app.sports import SPORTS_VENUES, boston_home_games, games_around
from app.weather import forecast_for_query

async def make_query(q: QueryInput) -> dict[str,Any]:
    """The search pipeline behind /api/query and /api/recommendations.
    Parse the text (Gemini or rules); get candidates (Neon catalog, else Google Places, else the OSM snapshot); route walks
    (ORS, non-Google venues only); fetch weather and games concurrently; keep places open, in budget and in the category;
    check T round trips for far venues (5 at a time in live mode); keep what fits the trip limit; score; return the top 8 with train
    reliability. A source that fails removes its signal instead of failing the search."""
    parsed=await parse_query_text(q.free_text)
    budget=parsed.get("budget",q.budget); walk=parsed.get("max_walk_min",q.max_walk_min)
    places = []
    catalog = None if config.DEMO else await catalog_places(q.lat, q.lng)
    if catalog:
        places = normalize_osm_candidates(q, catalog, parsed.get("category"))
    backup = bool(places)
    if places:
        HEALTH["overpass"].update(status="cached", checked_at=now_iso(), last_success_at=now_iso(),
                                  detail="OpenStreetMap places from Neon catalog; hours checked for requested time")
    else:
        places,_=await live_candidates(q,parsed.get("category"))
        backup=not config.DEMO and not places
        if backup: places=osm_candidates(q,parsed.get("category"))
        else: HEALTH["overpass"].update(status="disabled", detail="Standby: no catalog candidates; using Google Places or demo")
    # Google Places coordinates must not go to a non-Google routing service (Maps ToS 3.2.3(a),(c)), so only
    # non-Google candidates are routed; Google venues keep the labeled straight-line estimate.
    to_route=[v for v in places if routable(v)]
    routed=await routed_walk_minutes(q.lat,q.lng,to_route)
    for venue,minutes in zip(to_route,routed or []):
        if minutes is not None:
            venue["walk_min"],venue["walk_method"]=minutes,"routed"
    weather,games=await asyncio.gather(forecast_for_query(q),boston_home_games()) if not config.DEMO else (await forecast_for_query(q),None)
    if config.DEMO:  # one labeled demo game: TD Garden, 7 pm on the search's Boston date
        day=q.time.astimezone(ZoneInfo("America/New_York")).date()
        games=[{"start":datetime.combine(day,datetime.min.time(),ZoneInfo("America/New_York")).replace(hour=19),"venue":"TD Garden","label":"Bruins vs Demo Rivals (demo)"}]
        HEALTH["sports"].update(status="demo",detail="Demo game fixture at TD Garden, 7 pm")
    games=games_around(games,q.time)
    max_price={"$":1,"$$":2,"$$$":3}[budget]
    pre_candidates=[]
    for venue in places:
        if venue.get("lat") is None or venue.get("lng") is None: continue
        if venue.get("open_hours",{}).get("status_at_requested_time")!="open": continue
        # OSM has no price levels; backup venues stay eligible and the card says "price unknown".
        if venue.get("price_level") is None and not backup: continue
        if venue.get("price_level") is not None and venue["price_level"]>max_price: continue
        if not matches_category(venue,parsed.get("category")): continue
        pre_candidates.append(venue)
    # Walk-only searches skip the MBTA; otherwise check the T for places that are a long walk or beyond the limit.
    to_assess=[] if q.travel=="walk" else [v for v in pre_candidates if v.get("walk_min") is None or v["walk_min"]>min(walk,15)]
    origin_stops=[] if config.DEMO or not to_assess else await mbta_nearby_stops(q.lat,q.lng)
    if config.DEMO:
        HEALTH["mbta"].update(status="demo", detail="Demo transit fixtures (Red, Green and Orange Line trips)")
        plans={v["id"]: await assess_mbta_round_trip(q,v,origin_stops) for v in to_assess}
    else:
        limit=asyncio.Semaphore(5)  # bounds the MBTA burst (each venue can make dozens of calls) so 429s don't trip the breaker
        async def assess(v: dict[str, Any]) -> dict[str, Any]:
            async with limit: return await assess_mbta_round_trip(q,v,origin_stops)
        plan_values=await asyncio.gather(*(assess(v) for v in to_assess), return_exceptions=True)
        plans={v["id"]:(plan if isinstance(plan,dict) else {"reachable":False,"reach_value":0.0,"method":"unavailable","label":"MBTA plan unavailable"}) for v,plan in zip(to_assess,plan_values)}
    eligible=[]
    for v in pre_candidates:
        reach=reach_for(v.get("walk_min"),walk,plans.get(v["id"],{"reachable":False,"reach_value":0.0,"method":"unavailable"}),q.travel)
        if reach: eligible.append((v,reach))
    ratings=sorted(v["rating"] for v,_ in eligible if v.get("rating") is not None)
    median=statistics.median(ratings) if ratings else 3.0
    prefs=q.preference_tags or []
    candidates=[]
    for v,reach in eligible:
        v["walk_estimate"]={"minutes":v["walk_min"],"method":v.get("walk_method","fixture_estimate"),"label":"approx." if v.get("walk_method") not in (None,"routed") else None}
        near=None if games is None else [g for g in games if haversine(v["lat"],v["lng"],*SPORTS_VENUES[g["venue"]])<=SCORING["events"]["radius_m"]]
        v["nearby_events"]=None if near is None else len(near)
        v["nearby_games"]=[f'{g["label"]} at {g["venue"]}, {g["start"].astimezone(ZoneInfo("America/New_York")).strftime("%I:%M %p").lstrip("0")}' for g in near or []]
        scored=score_venue(v,median,weather,reach,prefs)
        candidates.append({"venue":v,"score":scored,"reachability":reach,
                           "explanation":(f"Open at your requested time, within budget, and about {v['walk_min']} minutes on foot; walk time is an estimate where labeled." if reach["method"]=="walking_fallback"
                                         else f"Open at your requested time and within budget; about {reach.get('total_min')} minutes door to door by T: {transit_summary(reach) or reach['outbound']['route']}."),
                           "reach_explanation":reach.get("label")})
    candidates.sort(key=lambda x:(-x["score"]["value"],x["venue"]["walk_min"]))  # ties (common in the OSM backup) go to the shorter walk
    candidates=candidates[:8]
    # How late the last train's line ran recently at its station, same direction (Tiger Data); only once enough trains have left.
    lasts=[last for c in candidates if (last:=c["reachability"].get("last_return")) and last.get("from_stop_id") and last.get("direction_id") is not None]
    stats=await reliability.recent([(l["route"],l["from_stop_id"],l["direction_id"]) for l in lasts])
    for l in lasts: l["reliability"]=stats.get((l["route"],l["from_stop_id"],l["direction_id"]))
    for c in candidates:
        c["explain_facts"]=explanation_facts(c)
    used=["google_places","mbta","nws","sports"]+(["overpass"] if backup else [])+(["routing"] if to_route else [])+(["gemini"] if q.free_text else [])+(["tiktok"] if prefs else [])
    payload = envelope({"query":{"time":q.time.isoformat(),"budget":budget,"lat":q.lat,"lng":q.lng,"max_walk_min":walk,"travel":q.travel,"free_text":q.free_text,"parsed_filters":parsed,"weather_override":q.weather_override,"preference_tags":prefs},"recommendations":candidates,"empty_message":None if candidates else "Nothing open and reachable at that time. Try an earlier hour or a higher budget.","weather":weather},used)
    payload["storage"] = await persist_recommendation_run(q.model_dump(mode="json"), payload)
    return payload
