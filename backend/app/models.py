"""Request models: client input is validated here, at the trust boundary.
"""
from __future__ import annotations
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

class QueryInput(BaseModel):
    """The search request. extra="forbid" rejects unknown fields and every value is bounded, so the pipeline can trust it."""
    model_config = ConfigDict(extra="forbid")
    free_text: str | None = Field(default=None, max_length=300)
    time: datetime
    budget: Literal["$", "$$", "$$$"]
    lat: float
    lng: float
    max_walk_min: int = Field(ge=1, le=120)  # the trip-time limit: door to door, on foot or by T
    travel: Literal["walk", "walk_t"] = "walk_t"
    weather_override: Literal["clear", "rain", "cold"] | None = None
    preference_tags: list[str] = Field(default_factory=list, max_length=12)

    @field_validator("lat")
    @classmethod
    def valid_lat(cls, v: float) -> float:
        if not math.isfinite(v) or not -90 <= v <= 90: raise ValueError("lat must be between -90 and 90")
        return v
    @field_validator("lng")
    @classmethod
    def valid_lng(cls, v: float) -> float:
        if not math.isfinite(v) or not -180 <= v <= 180: raise ValueError("lng must be between -180 and 180")
        return v
    @field_validator("time")
    @classmethod
    def within_day(cls, v: datetime) -> datetime:
        """Only the next 24 hours: MBTA schedules and NWS hourly forecasts don't reach further. A timezone is required to compare with train times."""
        if v.tzinfo is None: raise ValueError("time must include a timezone")
        now = datetime.now(timezone.utc)
        if not now <= v.astimezone(timezone.utc) <= now + timedelta(hours=24): raise ValueError("time must be within the next 24 hours")
        return v
    @field_validator("preference_tags")
    @classmethod
    def clean_preference_tags(cls, v: list[str]) -> list[str]:
        """Lowercase slugs, deduplicated and capped, because the tags come from the client (TikTok taste chips)."""
        out: list[str] = []
        seen: set[str] = set()
        for raw in v[:12]:
            tag = re.sub(r"[^a-z0-9_]+", "", str(raw).lower().replace("-", "_").replace(" ", "_"))[:40]
            if tag and tag not in seen:
                seen.add(tag)
                out.append(tag)
        return out

class ExplainInput(BaseModel):
    """The facts the frontend echoes back from a recommendation's explain_facts; bounded because it is client input."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=200)
    name: str = Field(max_length=120)
    categories: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=3)
    rating: float | None = Field(default=None, ge=0, le=5)
    review_count: int | None = Field(default=None, ge=0)
    price: Literal["$", "$$", "$$$"] | None = None
    walk_min: int | None = Field(default=None, ge=0, le=300)
    transit: str | None = Field(default=None, max_length=120)
    temperature_f: float | None = Field(default=None, ge=-60, le=130)
    rain_chance_pct: int | None = Field(default=None, ge=0, le=100)
    nearby_events: int | None = Field(default=None, ge=0)
