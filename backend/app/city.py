"""Boston open data (CKAN): recent 311 requests and business licenses for the neighborhood panel.
"""
from __future__ import annotations
import os
import time as clock
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from app import config
from app.config import HEALTH
from app.geo import haversine
from app.upstream import request_json

CKAN_BASE = os.getenv("BOSTON_CKAN_URL", "https://data.boston.gov/api/3/action")
CKAN_RESOURCES: dict[str, dict[str, Any]] = {}
CKAN_RESOLVED_AT = 0.0

def _field_name(fields: list[dict[str, Any]], aliases: tuple[str, ...]) -> str | None:
    """The dataset's real column name for the first alias present (case-insensitive); Boston renames columns between years."""
    names = {str(f.get("id", "")).casefold(): str(f.get("id", "")) for f in fields}
    return next((names[a.casefold()] for a in aliases if a.casefold() in names), None)

async def resolve_ckan_resources(force: bool = False) -> dict[str, dict[str, Any]]:
    """Finds the current 311 and business-license datasets on Boston's open data portal and maps their columns.
    Looked up from package metadata because resource IDs change; cached for a day once resolved, retried on each call
    while nothing resolves."""
    global CKAN_RESOLVED_AT
    if config.DEMO:
        return {}
    if CKAN_RESOURCES and not force and clock.time() - CKAN_RESOLVED_AT < 86400:
        return CKAN_RESOURCES
    packages = {
        "311": os.getenv("BOSTON_311_PACKAGE", "311-service-requests"),
        "licenses": os.getenv("BOSTON_LICENSE_PACKAGE", "active-food-establishment-licenses"),
    }
    resolved: dict[str, dict[str, Any]] = {}
    for role, package in packages.items():
        shown = await request_json("boston_ckan", f"{CKAN_BASE}/package_show", {"id": package})
        result = (shown or {}).get("result")
        if not result:
            HEALTH["boston_ckan"].update(status="disabled", detail=f"package_show failed for {role} dataset")
            continue
        resources = [r for r in result.get("resources", []) if r.get("datastore_active")]
        if role == "311":
            resources.sort(key=lambda r: ("new system" not in (r.get("name") or "").casefold(),
                                          str(datetime.now().year) not in (r.get("name") or "")))
        else:
            resources.sort(key=lambda r: ("license" not in (r.get("name") or "").casefold(), r.get("name") is None))
        if not resources:
            HEALTH["boston_ckan"].update(status="disabled", detail=f"No datastore resource found for {role}")
            continue
        resource = resources[0]
        sample = await request_json("boston_ckan", f"{CKAN_BASE}/datastore_search", {"resource_id": resource["id"], "limit": 1})
        fields = (sample or {}).get("result", {}).get("fields", [])
        if not fields:
            HEALTH["boston_ckan"].update(status="disabled", detail=f"Schema unavailable for {role}")
            continue
        item = {"package": package, "package_title": result.get("title"), "package_url": result.get("url") or f"https://data.boston.gov/dataset/{package}",
                "contact": result.get("contact_point"), "phone": result.get("contact_point_phone"),
                "resource_id": resource["id"], "resource_name": resource.get("name"), "fields": fields}
        if role == "311":
            item.update({"date_field": _field_name(fields, ("open_date", "open_dt", "open_datetime", "created_at", "created_date")),
                         "category_field": _field_name(fields, ("case_topic", "service_name", "case_title", "subject", "reason", "type", "request_type")),
                         "lat_field": _field_name(fields, ("latitude", "lat")), "lng_field": _field_name(fields, ("longitude", "lng", "lon"))})
            if not all(item.get(k) for k in ("date_field", "category_field", "lat_field", "lng_field")):
                HEALTH["boston_ckan"].update(status="disabled", detail="schema_unrecognized: 311 fields do not match supported aliases")
                continue
        else:
            item.update({"issued_field": _field_name(fields, ("issued", "issue_date", "license_date", "issued_date", "license_add_dt_tm")),
                         "name_field": _field_name(fields, ("business_name", "businessname", "dba_name", "dbaname", "business", "name")),
                         "lat_field": _field_name(fields, ("gpsy", "latitude", "lat")), "lng_field": _field_name(fields, ("gpsx", "longitude", "lng", "lon")),
                         "address_field": _field_name(fields, ("address", "descpremadd", "location"))})
            if not all(item.get(k) for k in ("issued_field", "name_field")):
                HEALTH["boston_ckan"].update(status="disabled", detail="schema_unrecognized: license fields do not match supported aliases")
                continue
        resolved[role] = item
    CKAN_RESOURCES.clear()
    CKAN_RESOURCES.update(resolved)
    CKAN_RESOLVED_AT = clock.time()
    return CKAN_RESOURCES

def _parse_city_date(value: Any) -> datetime | None:
    """A UTC datetime from the date formats Boston's datasets use, or None."""
    if value is None:
        return None
    raw = str(value).strip()
    for fmt in (None, "%m/%d/%Y", "%Y/%m/%d", "%m/%d/%y"):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00")) if fmt is None else datetime.strptime(raw, fmt)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None

async def ckan_records(role: str, start: datetime, limit: int = 10000) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
    """Rows of one resolved dataset, newest first: 311 pages back until it passes start (at most 10 pages), licenses take
    one page. meta['sampled'] says whether the window was cut short."""
    resources = await resolve_ckan_resources()
    meta = resources.get(role)
    if not meta:
        return None, None
    date_field = meta.get("date_field") or meta.get("issued_field")
    fields = [date_field, meta.get("category_field"), meta.get("lat_field"), meta.get("lng_field"),
              meta.get("name_field"), meta.get("address_field")]
    fields = list(dict.fromkeys(f for f in fields if f))
    page_limit = min(limit, 32000)
    offset = 0
    collected: list[dict[str, Any]] = []
    max_pages = 10 if role == "311" else 1
    complete_window = role != "311"
    for _ in range(max_pages):
        params = {"resource_id": meta["resource_id"], "limit": page_limit, "offset": offset,
                  "sort": f"{date_field} desc", "fields": ",".join(fields)}
        data = await request_json("boston_ckan", f"{CKAN_BASE}/datastore_search", params)
        result = (data or {}).get("result")
        if result is None:
            return meta, None
        page = result.get("records", [])
        if not page:
            break
        collected.extend(page)
        oldest = _parse_city_date(page[-1].get(date_field))
        if role != "311" or (oldest is not None and oldest < start) or len(page) < page_limit:
            complete_window = True
            break
        offset += len(page)
    meta["sampled"] = (len(collected) >= page_limit) if role != "311" else not complete_window
    return meta, collected

async def live_neighborhood(lat: float, lng: float, radius_m: int) -> dict[str, Any]:
    """Neighborhood panel: top 311 request types within radius_m over 90 days, the 30 newest business licenses within
    radius_m (unfiltered if the dataset has no coordinates), plus the 311 contact."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    meta311, rows311 = await ckan_records("311", cutoff)
    meta_licenses, rows_licenses = await ckan_records("licenses", cutoff, limit=3000)
    summary = None
    if meta311 and rows311 is not None:
        category_counts: Counter[str] = Counter()
        matched = 0
        for row in rows311:
            try:
                rlat, rlng = float(row.get(meta311["lat_field"])), float(row.get(meta311["lng_field"]))
            except (TypeError, ValueError):
                continue
            if haversine(lat, lng, rlat, rlng) > radius_m:
                continue
            opened = _parse_city_date(row.get(meta311["date_field"]))
            if opened is None or opened < cutoff:
                continue
            category = str(row.get(meta311["category_field"]) or "Uncategorized").strip()
            if category:
                category_counts[category] += 1
                matched += 1
        summary = {"period_start": cutoff.date().isoformat(), "period_end": datetime.now(timezone.utc).date().isoformat(),
                   "top_categories": [{"category": name, "count": count} for name, count in category_counts.most_common(8)],
                   "records_considered": len(rows311), "spatial_records_matched": matched,
                   "sampled": meta311.get("sampled", True), "source_ref": meta311["package_url"]}
    licenses = None
    if meta_licenses and rows_licenses is not None:
        licenses = []
        for row in rows_licenses:
            issued = _parse_city_date(row.get(meta_licenses["issued_field"]))
            if issued is None or issued < cutoff:
                continue
            item = {"name": row.get(meta_licenses["name_field"]), "issued_at": issued.date().isoformat(),
                    "source_ref": meta_licenses["package_url"]}
            try:
                license_lat, license_lng = float(row.get(meta_licenses.get("lat_field"))), float(row.get(meta_licenses.get("lng_field")))
                if -90 <= license_lat <= 90 and -180 <= license_lng <= 180:
                    distance = haversine(lat, lng, license_lat, license_lng)
                    if distance <= radius_m:
                        item.update({"lat": license_lat, "lng": license_lng, "distance_m": round(distance)})
                    else:
                        continue
            except (TypeError, ValueError):
                if meta_licenses.get("lat_field") and meta_licenses.get("lng_field"):
                    continue
            if meta_licenses.get("address_field"):
                item["address"] = row.get(meta_licenses["address_field"])
            licenses.append(item)
        licenses.sort(key=lambda x: x["issued_at"], reverse=True)
        licenses = licenses[:30]
    contact = None
    contact_meta = meta311 or meta_licenses
    if contact_meta:
        contact = [{"name": contact_meta.get("contact") or "Boston 311", "service": "City service requests and public data",
                    "phone": contact_meta.get("phone") or "311", "url": "https://www.boston.gov/departments/boston-311",
                    "distance_m": 0, "source_ref": contact_meta["package_url"]}]
    return {"center": {"lat": lat, "lng": lng}, "radius_m": radius_m, "311": summary,
            "business_licenses": licenses, "business_licenses_source": meta_licenses.get("package_title") if meta_licenses else None,
            "business_licenses_sampled": bool(meta_licenses and meta_licenses.get("sampled")),
            "section_status": {"311": "available" if summary is not None else "unavailable",
                               "business_licenses": "available" if licenses is not None else "unavailable"},
            "city_contacts": contact}
