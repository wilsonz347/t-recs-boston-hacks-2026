"""Weather at the requested hour from the National Weather Service (no key needed).
"""
from __future__ import annotations
from datetime import datetime
from typing import Any
from app import config
from app.config import HEALTH
from app.models import QueryInput
from app.upstream import request_json

NWS_BASE = "https://api.weather.gov"

# NWS requires an identifying User-Agent; the repo URL is the contact.
NWS_HEADERS = {"User-Agent": "BoundlessBostonNavigator (https://github.com/paruchurisid/Boundless-Boston)", "Accept": "application/geo+json"}

def nws_period_at(data: dict[str, Any] | None, target: datetime) -> dict[str, Any] | None:
    """The hourly NWS forecast period covering target, as temperature_f and precipitation_chance_pct."""
    for period in (data or {}).get("properties", {}).get("periods", []):
        try:
            begins, ends = datetime.fromisoformat(period["startTime"]), datetime.fromisoformat(period["endTime"])
            temp = float(period["temperature"])
        except (KeyError, TypeError, ValueError):
            continue
        if begins <= target < ends:
            if period.get("temperatureUnit") == "C":
                temp = temp * 9 / 5 + 32
            chance = (period.get("probabilityOfPrecipitation") or {}).get("value")
            return {"temperature_f": temp, "precipitation_chance_pct": chance, "forecast_for": period["startTime"], "source": "nws"}
    return None

async def forecast_for_query(q: QueryInput) -> dict[str, Any]:
    """Temperature and rain chance at the requested hour (fixture in demo mode), with the UI's weather override applied.
    NWS takes two calls: /points gives the hourly forecast URL for that grid cell."""
    if config.DEMO:
        result = {"temperature_f": 55.0, "precipitation_chance_pct": 0, "source": "demo_fixture"}
    else:
        # NWS redirects coordinates with more than 4 decimals, so round first.
        point = await request_json("nws", f"{NWS_BASE}/points/{q.lat:.4f},{q.lng:.4f}", headers=NWS_HEADERS)
        hourly_url = (point or {}).get("properties", {}).get("forecastHourly")
        data = await request_json("nws", hourly_url, headers=NWS_HEADERS) if hourly_url else None
        result = nws_period_at(data, q.time)
        if result is None:
            result = {"temperature_f": None, "precipitation_chance_pct": None, "forecast_for": q.time.isoformat(), "source": "unavailable"}
            if HEALTH["nws"]["status"] not in ("disabled", "open-circuit"):
                HEALTH["nws"].update(status="disabled", detail="Forecast hour unavailable")
    if q.weather_override == "rain":
        result["precipitation_chance_pct"] = 100
        result["override"] = "rain"
    elif q.weather_override == "cold":
        result["temperature_f"] = min(float(result.get("temperature_f") or 40), 35.0)
        result["override"] = "cold"
    return result
