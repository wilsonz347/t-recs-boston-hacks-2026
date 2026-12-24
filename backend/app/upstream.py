"""The HTTP gateway: every outbound API call goes through request_json, which adds a SQLite TTL cache, one retry
with jitter, and a per-source circuit breaker.
"""
from __future__ import annotations
import hashlib
import json
import os
import random
import sqlite3
import time as clock
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import httpx
from app import config
from app.config import HEALTH, ROOT, SOURCES, now_iso

DB_PATH = Path(os.getenv("CACHE_DB", str(ROOT / ".cache" / "public-cache.sqlite3")))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
with sqlite3.connect(DB_PATH) as _db:
    _db.execute("CREATE TABLE IF NOT EXISTS cache(source TEXT,key TEXT,payload TEXT,fetched REAL,PRIMARY KEY(source,key))")
FAILURES: dict[str, int] = {s: 0 for s in SOURCES}
OPEN_UNTIL: dict[str, float] = {}
HALF_OPEN_PROBES: set[str] = set()
TTL = {"google_places": 300, "mbta": 60, "nws": 600, "boston_ckan": 3600}

def cache_get(source: str, params: dict[str, Any]) -> Any | None:
    """A cached payload for (source, params) if younger than that source's TTL, else None. The key is a SHA-256 of the sorted
    params, so equal requests share an entry; SQLite keeps the cache across restarts."""
    key = hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with sqlite3.connect(DB_PATH) as db:
        row = db.execute("SELECT payload,fetched FROM cache WHERE source=? AND key=?", (source,key)).fetchone()
    if not row: return None
    age = clock.time() - row[1]
    if age > TTL.get(source, 600): return None
    HEALTH[source].update(status="cached", cache_age_s=round(age), last_success_at=datetime.fromtimestamp(row[1], timezone.utc).isoformat())
    return json.loads(row[0])

def cache_put(source: str, params: dict[str, Any], payload: Any) -> None:
    """Stores a payload with its fetch time; INSERT OR REPLACE keeps one row per key."""
    key = hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with sqlite3.connect(DB_PATH) as db:
        db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?)", (source,key,json.dumps(payload),clock.time()))

def normalized_params(params: dict[str, Any]) -> dict[str, Any]:
    """Rounds top-level lat/lng keys to 4 decimals (about 11 m). request_json nests the query params under "params",
    so its cache keys are not rounded today."""
    result = dict(params)
    for k in ("lat", "lng"):
        if k in result: result[k] = round(float(result[k]), 4)
    return result

def upstream_reason(response: httpx.Response) -> str:
    """Short, non-secret reason from a Google-style error body (status, ErrorInfo reason, quota names); '' otherwise."""
    try:
        err = response.json()["error"]
        parts = [str(err.get("status") or "")]
        for detail in err.get("details") or []:
            meta = detail.get("metadata") or {}
            parts += [str(detail.get("reason") or ""), str(meta.get("quota_metric") or ""), str(meta.get("quota_limit") or "")]
    except Exception:  # display-only: a malformed body must never break request_json or its breaker bookkeeping
        return ""
    return " ".join(p for p in parts if p)[:160]

async def request_json(source: str, url: str, params: dict[str, Any] | None = None,
                       headers: dict[str, str] | None = None, method: str = "GET",
                       json_body: dict[str, Any] | None = None, timeout: float = 4.0) -> Any | None:
    """One outbound HTTP path with bounded retries, cache, and per-source breaker.
    Order: demo mode, open circuit (serve cache), fresh cache, then the call. One retry with jitter on 429, 5xx, a
    network error or an unparseable body. Three failures in a row open the circuit for 60 s; after that, one half-open probe at a time.
    Google, Gemini and ORS responses are never cached (Places terms, user text, echoed coordinates)."""
    if config.DEMO:
        return None
    params = params or {}
    cache_key = normalized_params({"url": url, "params": params, "body": json_body, "method": method})
    cache_allowed = source not in ("google_places", "gemini", "gemini_explain", "routing")  # Places terms; no user free text; ORS echoes origin + Places coordinates
    if clock.time() < OPEN_UNTIL.get(source, 0):
        cached_when_open = cache_get(source, cache_key) if cache_allowed else None
        HEALTH[source].update(status="open-circuit", detail="Circuit open for 60 seconds")
        return cached_when_open
    cached = cache_get(source, cache_key) if cache_allowed else None
    if cached is not None:
        HEALTH[source].update(status="cached")
        return cached
    if source in OPEN_UNTIL:
        if source in HALF_OPEN_PROBES:
            HEALTH[source].update(status="open-circuit", detail="Half-open probe already in progress")
            return None
        HALF_OPEN_PROBES.add(source)
    retryable_status = False
    last_code, last_reason = None, ""
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
                response = await client.request(method, url, params=params, headers=headers, json=json_body)
            last_code = response.status_code
            if response.status_code >= 400:
                last_reason = upstream_reason(response)
            retryable_status = response.status_code == 429 or response.status_code >= 500
            if retryable_status and attempt == 0:
                await asyncio.sleep(random.uniform(0.1, 0.4))
                continue
            response.raise_for_status()
            payload = response.json()
            if cache_allowed:
                cache_put(source, cache_key, payload)
            FAILURES[source] = 0
            OPEN_UNTIL.pop(source, None)
            HALF_OPEN_PROBES.discard(source)
            HEALTH[source].update(status="live", checked_at=now_iso(), last_success_at=now_iso(), cache_age_s=0, detail="")
            return payload
        except httpx.HTTPStatusError as exc:
            retryable_status = exc.response.status_code == 429 or exc.response.status_code >= 500
            if retryable_status and attempt == 0:
                await asyncio.sleep(random.uniform(0.1, 0.4))
                continue
            break
        except (httpx.TransportError, ValueError):  # TransportError covers timeouts, connect, protocol and proxy errors
            if attempt == 0:
                await asyncio.sleep(random.uniform(0.1, 0.4))
                continue
            break
    FAILURES[source] += 1
    HALF_OPEN_PROBES.discard(source)
    status = ("upstream unavailable" if retryable_status else "upstream request failed") + (f" (HTTP {last_code}{': ' + last_reason if last_reason else ''})" if last_code else " (no response)")
    HEALTH[source].update(status="disabled", checked_at=now_iso(), detail=status)
    if FAILURES[source] >= 3:
        OPEN_UNTIL[source] = clock.time() + 60
        HEALTH[source].update(status="open-circuit", detail="Three consecutive request failures")
    return cache_get(source, cache_key) if cache_allowed else None
