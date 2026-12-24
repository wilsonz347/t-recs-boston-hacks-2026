"""Free-text search parsing and the "Why this?" explanation. Gemini is optional: keyword rules and template text
take over when it is not configured or fails, and its output is validated like client input.
"""
from __future__ import annotations
import json
import os
import re
from typing import Any
from app import config
from app.config import HEALTH
from app.mbta import transit_summary
from app.places import CATEGORIES
from app.upstream import request_json

def parse_free_text(text: str | None) -> dict[str, Any]:
    """Keyword rules for the search box: budget, walking limit and the first matching category. Used when Gemini is not
    configured or fails, so search always works."""
    if not text: return {}
    s=text.lower(); out={}
    if any(x in s for x in ("cheap","inexpensive","budget")): out["budget"]="$"
    walk=re.search(r"(?:under|within|less than)\s+(\d+)\s*(?:min|minute)",s)
    if walk: out["max_walk_min"]=int(walk.group(1))
    for word, category in (
        ("ramen", "noodles"), ("pho", "noodles"), ("noodle", "noodles"),
        ("pizza", "pizza"), ("sushi", "sushi"), ("seafood", "seafood"), ("oyster", "seafood"),
        ("italian", "italian"), ("mexican", "mexican"), ("taco", "mexican"),
        ("chinese", "chinese"), ("thai", "thai"), ("indian", "indian"),
        ("japanese", "japanese"), ("vietnamese", "vietnamese"), ("korean", "korean"),
        ("mediterranean", "mediterranean"), ("greek", "mediterranean"),
        ("steak", "steak"), ("bbq", "bbq"), ("barbecue", "bbq"),
        ("burger", "hamburger"), ("brunch", "brunch"), ("breakfast", "breakfast"),
        ("coffee", "cafe"), ("cafe", "cafe"), ("park", "park"),
        ("restaurant", "restaurant"),
    ):
        if word in s:
            out["category"] = category
            break
    return out

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_SCHEMA = {"type": "OBJECT", "properties": {
    "budget": {"type": "STRING", "enum": ["$", "$$", "$$$"], "nullable": True},
    "max_walk_min": {"type": "INTEGER", "nullable": True},
    "category": {"type": "STRING", "enum": CATEGORIES, "nullable": True}}}
GEMINI_PROMPT = ("Extract search filters from a Boston night-out request. Set a field only when the request states or clearly "
                 "implies it: budget ($ cheap, $$ moderate, $$$ upscale), max_walk_min (walking limit in minutes), "
                 "category (closest of: " + ", ".join(CATEGORIES) + "; prefer a cuisine like seafood or italian over bare restaurant). "
                 "Otherwise use null.\nRequest: ")

def valid_filters(raw: Any) -> dict[str, Any]:
    """Keep only filters that pass the same bounds as the request schema; the model's output is untrusted."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    if raw.get("budget") in ("$", "$$", "$$$"): out["budget"] = raw["budget"]
    walk = raw.get("max_walk_min")
    if isinstance(walk, int) and not isinstance(walk, bool) and 1 <= walk <= 120: out["max_walk_min"] = walk
    if raw.get("category") in CATEGORIES: out["category"] = raw["category"]
    return out

async def parse_query_text(text: str | None) -> dict[str, Any]:
    """Gemini when configured; the deterministic rules otherwise or on any failure."""
    if not text:
        return {}
    key = os.getenv("GEMINI_API_KEY")
    if config.DEMO or not key:
        HEALTH["gemini"].update(status="demo" if config.DEMO else "disabled", detail="Rule-based parser in use" if config.DEMO else "GEMINI_API_KEY is not configured")
        return {**parse_free_text(text), "parser": "rules"}
    body = {"contents": [{"parts": [{"text": GEMINI_PROMPT + text}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": GEMINI_SCHEMA, "temperature": 0}}
    model = os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite"  # an empty GEMINI_MODEL= line means default
    data = await request_json("gemini", GEMINI_URL.format(model=model), headers={"x-goog-api-key": key}, method="POST", json_body=body)
    try:
        return {**valid_filters(json.loads(data["candidates"][0]["content"]["parts"][0]["text"])), "parser": "gemini"}
    except (TypeError, KeyError, IndexError, ValueError):
        return {**parse_free_text(text), "parser": "rules"}

EXPLAIN_SCHEMA = {"type": "OBJECT", "properties": {"why": {"type": "STRING"}}, "required": ["why"]}
EXPLAIN_PROMPT = ("Write one friendly sentence (max 25 words) on why this place fits tonight. Use only the facts given; "
                  "do not invent hours, prices, ratings, events or distances. Return JSON {why}.\nPlace: ")

def explanation_facts(rec: dict[str, Any]) -> dict[str, Any]:
    """The only facts the "Why this?" sentence may use, cut to ExplainInput's bounds. The frontend sends them back to
    /api/explain, so the server keeps no state between a search and its explanations."""
    v, comps = rec["venue"], rec["score"]["components"]
    weather = comps["weather"]["raw"]
    return {"id": v["id"], "name": v["name"][:120], "categories": [str(c)[:40] for c in v.get("categories", [])[:3]], "rating": v.get("rating"),
            "review_count": v.get("review_count"), "price": "$" * v["price_level"] if v.get("price_level") else None,
            "walk_min": v.get("walk_min"), "transit": (transit_summary(rec["reachability"]) or rec["reachability"].get("label") or "")[:120] or None,
            "temperature_f": weather.get("temperature_f"), "rain_chance_pct": weather.get("precipitation_chance_pct"),
            "nearby_events": comps["events"]["raw"].get("nearby_events")}

def grounded(why: Any, facts: dict[str, Any]) -> bool:
    """One short sentence whose every number appears in that place's facts (a cheap check against invented figures)."""
    if not isinstance(why, str) or not 0 < len(why) <= 220:
        return False
    def numbers(text: str) -> set[float]:  # by value, so "53" matches 53.0 and "4,000" stays 4000
        return {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
    return numbers(why) <= numbers(json.dumps(facts))

async def gemini_explanation(facts: dict[str, Any]) -> str | None:
    """A grounded one-line explanation for one place, or None so the caller keeps the template."""
    key = os.getenv("GEMINI_API_KEY")
    if config.DEMO or not key:
        return None
    body = {"contents": [{"parts": [{"text": EXPLAIN_PROMPT + json.dumps(facts)}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": EXPLAIN_SCHEMA, "temperature": 0.4}}
    model = os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite"
    # On demand from one card, so a slower reply is fine; one generation occasionally takes 5-6 s.
    data = await request_json("gemini_explain", GEMINI_URL.format(model=model), headers={"x-goog-api-key": key}, method="POST", json_body=body, timeout=10.0)
    try:
        why = json.loads(data["candidates"][0]["content"]["parts"][0]["text"])["why"].strip()
    except (TypeError, KeyError, IndexError, ValueError, AttributeError):
        return None
    return why if grounded(why, facts) else None
