"""Distance and walking-time helpers.
"""
from __future__ import annotations
import math

def haversine(a: float,b: float,c: float,d: float) -> float:
    """Great-circle distance in meters between (lat a, lng b) and (lat c, lng d)."""
    r=6371000; p1,p2=math.radians(a),math.radians(c); dp=math.radians(c-a); dl=math.radians(d-b)
    x=math.sin(dp/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2*r*math.asin(math.sqrt(x))

def walk_estimate_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    """Walking minutes from straight-line distance, for venues that can't be routed."""
    # Conservative street-grid multiplier over straight-line distance; always disclosed as an estimate.
    return max(1, math.ceil(haversine(lat1, lng1, lat2, lng2) * 1.3 / 78.0))
