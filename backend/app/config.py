"""Settings and the source health registry: loaded once at import, shared by every module.

DEMO is read as config.DEMO everywhere (not imported by name), so tests can switch demo mode in one place.
"""
from __future__ import annotations
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")
SCORING = yaml.safe_load((ROOT / "scoring" / "weights.yaml").read_text())
assert abs(sum(SCORING["weights"].values()) - 1.0) < 1e-9, "scoring/weights.yaml weights must sum to 1"
DEMO = os.getenv("APP_MODE", "demo") == "demo"
SOURCES = ["google_places", "mbta", "nws", "boston_ckan", "sports", "ticketmaster", "yelp", "overpass", "routing", "gemini", "census_acs", "gemini_explain", "tiktok"]  # gemini_explain: own breaker, so explain load cannot disable query parsing
HEALTH: dict[str, dict[str, Any]] = {s: {"source": s, "status": "demo" if DEMO and s in SOURCES[:4] else "disabled", "checked_at": None, "last_success_at": None, "cache_age_s": None, "detail": "Fixture mode" if DEMO and s in SOURCES[:4] else "Not configured"} for s in SOURCES}
HEALTH["tiktok"].update(status="demo" if DEMO else "disabled", detail="Login Kit personalization only" if DEMO else "TIKTOK_CLIENT_KEY is not configured")

def now_iso() -> str:
    """Current UTC time as ISO 8601 ending in Z, the format of every timestamp in a response."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def source_use(source: str, status: str | None = None) -> dict[str, Any]:
    """How one source was used in a response: its health status, data age, and the attribution its terms require."""
    h = HEALTH[source]
    attributions = {
        "google_places": [{"source": source, "text": "Google Maps", "url": "https://maps.google.com", "required_logo": "Google Maps", "translate_no": True}],
        "mbta": [{"source": source, "text": "MBTA V3 API", "url": "https://api-v3.mbta.com/"}],
        "nws": [{"source": source, "text": "Weather data by the National Weather Service", "url": "https://www.weather.gov/"}],
        "boston_ckan": [{"source": source, "text": "City of Boston Open Data", "url": "https://data.boston.gov/"}],
        "sports": [{"source": source, "text": "Game schedules: MLB Stats API (© MLB Advanced Media) and NHL", "url": "https://statsapi.mlb.com/"}],
        "overpass": [{"source": source, "text": "© OpenStreetMap contributors (ODbL)", "url": "https://www.openstreetmap.org/copyright"}],
        "routing": [{"source": source, "text": "© openrouteservice.org by HeiGIT | Map data © OpenStreetMap contributors", "url": "https://openrouteservice.org/"}],
        "tiktok": [{"source": source, "text": "TikTok Display API (user-authorized)", "url": "https://developers.tiktok.com/"}],
    }
    return {"source": source, "status": status or h["status"], "observed_at": h["last_success_at"], "cache_age_s": h["cache_age_s"], "attribution": attributions.get(source, [])}

def envelope(data: dict[str, Any], used: list[str]) -> dict[str, Any]:
    """Every response carries the sources it used and when it was generated, so the UI can show where each number came from."""
    return {**data, "sources_used": [source_use(s) for s in used], "generated_at": now_iso()}
