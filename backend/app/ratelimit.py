"""Sliding-window rate limiting for the endpoints that spend external API quota.
"""
from __future__ import annotations
import time as clock
from collections import deque
from fastapi import Request
from fastapi.responses import JSONResponse
from app.config import now_iso

# Per-visitor and site-wide sliding windows (requests per 60 s) on the endpoints that spend Google/Gemini/ORS/MBTA quota.
RATE_LIMITS = {"/api/query": (30, 120), "/api/recommendations": (30, 120), "/api/explain": (30, 120), "/api/reliability": (30, 120)}
_HITS: dict[tuple[str, str], deque[float]] = {}

def client_key(request: Request) -> str:
    """The visitor's IP: the per-visitor rate-limit key."""
    # shortcut: trusts the left-most X-Forwarded-For (set by Render's proxies), which a client can spoof to dodge the
    # per-visitor limit; the site-wide cap still bounds total spend. Upgrade if Render exposes a verified client-IP header.
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")

async def rate_limit(request: Request, call_next):
    """Sliding-window rate limit per visitor and site-wide on the endpoints that spend API quota. Each key keeps a deque
    of request times from the last 60 s; old ones are popped from the left, so a request costs amortized O(1)."""
    limits = RATE_LIMITS.get(request.url.path)
    if limits and request.method != "OPTIONS":  # CORS preflights don't spend quota
        now, path = clock.time(), request.url.path
        windows = [((client_key(request), path), limits[0]), (("*", path), limits[1])]
        for key, cap in windows:
            hits = _HITS.get(key) or deque()  # no entry until accepted, so rejected floods can't grow memory
            while hits and hits[0] <= now - 60:
                hits.popleft()
            if len(hits) >= cap:
                retry = max(1, int(hits[0] + 60 - now) + 1)
                who = "this visitor" if key[0] != "*" else "the site"
                return JSONResponse(status_code=429, headers={"Retry-After": str(retry)},
                                    content={"error": {"code": "rate_limited", "message": f"Too many requests from {who}; try again in {retry} s."},
                                             "sources_used": [], "generated_at": now_iso()})
        for key, _ in windows:
            _HITS.setdefault(key, deque()).append(now)
        if len(_HITS) > 5000:  # forget idle visitors so memory stays bounded
            for key in [k for k, v in _HITS.items() if not v or v[-1] <= now - 60]:
                del _HITS[key]
    return await call_next(request)
