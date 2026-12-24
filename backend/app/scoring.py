"""Scoring and reachability: the weighted venue score and the walk-or-T eligibility rule.
"""
from __future__ import annotations
from typing import Any
from app.config import SCORING

def taste_score(categories: list[str] | None, preference_tags: list[str] | None) -> dict[str, Any]:
    """Overlap between venue categories and user preference tags (Jaccard). Missing tags drop the component."""
    prefs = {t for t in (preference_tags or []) if t}
    cats = {c for c in (categories or []) if c}
    if not prefs:
        return {"value": 0.0, "raw": {"preference_tags": [], "categories": sorted(cats), "intersection": []}, "sources": ["tiktok", "saved_places"], "missing_reason": "no_preference_data"}
    if not cats:
        return {"value": 0.0, "raw": {"preference_tags": sorted(prefs), "categories": [], "intersection": []}, "sources": ["tiktok", "saved_places"], "missing_reason": None}
    inter = prefs & cats
    union = prefs | cats
    value = len(inter) / len(union) if union else 0.0
    return {"value": min(1.0, max(0.0, value)), "raw": {"preference_tags": sorted(prefs), "categories": sorted(cats), "intersection": sorted(inter)}, "sources": ["tiktok", "saved_places"], "missing_reason": None}

def score_venue(v: dict[str,Any], median: float, weather: dict[str,Any], reach: dict[str, Any], preference_tags: list[str] | None = None) -> dict[str,Any]:
    """Weighted score in [0, 1] from six components; weights live in scoring/weights.yaml.
    Quality is a Bayesian average: the rating is pulled toward the median by m prior reviews, so 5.0 from 3 reviews doesn't
    beat 4.6 from 2,000. Each component keeps its raw inputs so the card can show the breakdown."""
    cfg=SCORING
    delta=v.get("momentum_delta"); momentum=min(1,max(0,delta or 0)/10)
    momentum_meta=v.get("momentum_meta") or {"method":"demo_fixture","label":"demo"}
    reviews=v.get("review_count") or 0; rating=v.get("rating"); m=cfg["quality"]["prior_reviews_m"]
    quality=.5 if rating is None else ((reviews/(reviews+m))*rating+(m/(reviews+m))*median)/cfg["quality"]["rating_max"]
    reach_value=float(reach.get("reach_value", 0.0))
    nearby=v.get("nearby_events"); events=0.0 if nearby is None else min(1.0, nearby/cfg["events"]["saturation_count"])
    w=cfg["weather"]
    adverse=(weather.get("precipitation_chance_pct") or 0)>=w["precipitation_chance_threshold_pct"] or (weather.get("temperature_f") is not None and weather["temperature_f"]<w["cold_threshold_f"])
    mood=w["indoor_adverse"] if (adverse and v["indoor_outdoor"]=="indoor") else (w["outdoor_adverse"] if adverse and v["indoor_outdoor"]=="outdoor" else w["neutral_type"])
    taste=taste_score(v.get("categories"), preference_tags)
    components={"momentum":{"value":momentum,"raw":{"review_delta_30d":delta,**momentum_meta},"sources":["google_places"],"label":momentum_meta.get("label"),"missing_reason":momentum_meta.get("missing_reason")},
                "quality":{"value":quality,"raw":{"rating":rating,"review_count":reviews,"prior_reviews":m,"prior_rating":median},"sources":["google_places"],"missing_reason":"no rating" if rating is None else None},
                "reach":{"value":reach_value,"raw":reach,"sources":["mbta"]},
                "events":{"value":events,"raw":{"nearby_events":nearby,"games":v.get("nearby_games") or []},"sources":["sports"],"missing_reason":"event data unavailable" if nearby is None else None},
                "weather":{"value":mood,"raw":weather,"sources":["nws"],"missing_reason":"weather unavailable" if weather.get("temperature_f") is None and weather.get("precipitation_chance_pct") is None else None},
                "taste":taste}
    # Components without data drop out and the rest are rescaled, so missing sources never cap the score.
    available=sum(cfg["weights"][k] for k,c in components.items() if not c.get("missing_reason"))
    for k,c in components.items():
        c["base_weight"]=cfg["weights"][k]
        c["weight"]=0.0 if c.get("missing_reason") else c["base_weight"]/available
    total=sum(c["value"]*c["weight"] for c in components.values())
    return {"value":round(total,4),"components":components}

def reach_for(walk_min: int | None, trip_limit: int, plan: dict[str, Any], travel: str = "walk_t") -> dict[str, Any] | None:
    """Eligible if the walk, or the door-to-door T trip with a train back, fits the trip-time limit; the faster one wins.
    A plan without total_min (older shape) counts as fitting. Walk-only searches ignore transit."""
    walkable = walk_min is not None and walk_min <= trip_limit
    total = plan.get("total_min")
    by_t = travel == "walk_t" and bool(plan.get("reachable")) and (total is None or total <= trip_limit)
    if by_t and (not walkable or total is None or total < walk_min):
        return plan
    if walkable:
        return {"reachable": True, "reach_value": SCORING["reach"]["walking_fallback"], "method": "walking_fallback",
                "outbound": None, "return": None, "last_return": None, "total_min": walk_min, "label": "Within walking range"}
    return None
