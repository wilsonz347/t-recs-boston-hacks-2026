"""T-Recs API: the FastAPI app, startup, and endpoints. The work happens in the modules each endpoint calls:
pipeline (search), gemini (explanations), city (neighborhood), reliability (train delays).
"""
from __future__ import annotations
import os
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from app.tiktok import init_session_db, router as tiktok_router
from app.neon import status as neon_status
from app import reliability
from app import config
from app.city import live_neighborhood, resolve_ckan_resources
from app.config import HEALTH, SOURCES, envelope
from app.gemini import gemini_explanation
from app.models import ExplainInput, QueryInput
from app.pipeline import make_query
from app.ratelimit import rate_limit

app = FastAPI(title="Boundless Boston Navigator API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:5173").split(","),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    allow_credentials=True,
)
app.include_router(tiktok_router)
app.middleware("http")(rate_limit)

@app.on_event("startup")
async def discover_boston_resources() -> None:
    """Startup: the TikTok session table, the CKAN datasets (live mode), and the train recorder when RUN_RECORDER=1."""
    init_session_db()
    # Resolve CKAN resource IDs from package metadata; never pin deployment-specific IDs.
    if not config.DEMO:
        await resolve_ckan_resources(force=True)
    # RUN_RECORDER=1 records train reliability inside the API (Render), so no always-on laptop is needed.
    if os.getenv("RUN_RECORDER") == "1" and reliability.configured():
        until = reliability.recorder_until()
        if until is None or datetime.now(timezone.utc) < until:
            task = asyncio.create_task(reliability.run_recorder())
            _BACKGROUND.add(task)
            task.add_done_callback(_recorder_done)

def _recorder_done(task: asyncio.Task) -> None:
    """Logs why the recorder stopped and drops its task reference."""
    _BACKGROUND.discard(task)
    if not task.cancelled() and task.exception():
        print(f"train recorder stopped: {type(task.exception()).__name__}", flush=True)

_BACKGROUND: set[asyncio.Task] = set()  # keeps the recorder task referenced so it is not garbage-collected

@app.get("/api/health")
def health() -> dict[str,Any]:
    """Liveness check, with the Neon and Tiger database status."""
    return {"status":"ok", "neon": neon_status(), "tiger": reliability.status()}

@app.post("/api/query")
async def query(q: QueryInput) -> dict[str,Any]:
    """Search (JSON body, validated against QueryInput before this runs)."""
    return await make_query(q)

@app.post("/api/explain")
async def explain(f: ExplainInput) -> dict[str,Any]:
    """One card's "Why this?" sentence, or explanation=None so the UI keeps its template text."""
    why=await gemini_explanation(f.model_dump())
    return envelope({"id":f.id,"explanation":why,"source":"gemini" if why else "unavailable"},["gemini_explain"])

@app.get("/api/recommendations")
async def recommendations(time: datetime, budget: Literal["$","$$","$$$"], lat: float, lng: float, max_walk_min: int=Query(ge=1,le=120), travel: Literal["walk","walk_t"]="walk_t", free_text: str|None=None, weather_override: Literal["clear","rain","cold"]|None=None, preference_tags: list[str]|None=Query(default=None)) -> dict[str,Any]:
    """The same search as POST /api/query, with query parameters."""
    return await make_query(QueryInput(time=time,budget=budget,lat=lat,lng=lng,max_walk_min=max_walk_min,travel=travel,free_text=free_text,weather_override=weather_override,preference_tags=preference_tags or []))

@app.get("/api/neighborhood")
async def neighborhood(lat:float=Query(ge=-90,le=90),lng:float=Query(ge=-180,le=180),radius_m:int=Query(ge=50,le=5000)) -> dict[str,Any]:
    """311 and business-license summary around a point (fixture in demo mode)."""
    if not config.DEMO:
        result=await live_neighborhood(lat,lng,radius_m)
        return envelope(result,["boston_ckan"])
    return envelope({"center":{"lat":lat,"lng":lng},"radius_m":radius_m,"311":{"period_start":(datetime.now(timezone.utc)-timedelta(days=90)).date().isoformat(),"period_end":datetime.now(timezone.utc).date().isoformat(),"top_categories":[{"category":"Street cleaning","count":42},{"category":"Pothole","count":28},{"category":"Sidewalk repair","count":19}]},"business_licenses":[{"name":"Newbury Street Cafe","issued_at":(datetime.now(timezone.utc)-timedelta(days=12)).date().isoformat(),"lat":42.351,"lng":-71.071,"source_ref":"demo-license-001"}],"city_contacts":[{"name":"311 Boston","service":"City services and non-emergency requests","phone":"311","url":"https://www.boston.gov/departments/boston-311","distance_m":0,"source_ref":"demo-contact-311"}]},["boston_ckan"])

@app.get("/api/reliability")
async def train_reliability(route: str=Query(pattern=r"^[A-Za-z0-9-]{1,40}$"), stop: str=Query(pattern=r"^[A-Za-z0-9-]{1,40}$"), direction: int=Query(ge=0,le=1), hours: int=Query(reliability.WINDOW_H,ge=1,le=24)) -> dict[str,Any]:
    """Delay history for one line at one station: 15-minute buckets over the last hours, plus the card average when
    hours is 12. Route and stop are pattern-checked client input."""
    stats=(await reliability.recent([(route,stop,direction)])).get((route,stop,direction)) if hours==reliability.WINDOW_H else None
    return envelope({"route":route,"stop":stop,"direction":direction,"hours":hours,"min_trains":reliability.MIN_TRAINS,"recent":stats,"timeline":await reliability.timeline(route,stop,hours)},[])

@app.get("/api/sources/health")
def source_health() -> dict[str,Any]:
    """Health of every data source: live, cached, demo, disabled or open-circuit."""
    return envelope({"sources":[HEALTH[s] for s in SOURCES]},[])
