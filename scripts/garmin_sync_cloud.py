#!/usr/bin/env python3
"""Garmin Personal API sync for GitHub Actions. Reads key from GARMIN_KEY env var."""
import datetime as dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://personal.connectapi.garmin.cn"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
OUT = "garmin_dashboard_data.js"


def get_token(key):
    # Official Personal API: POST with Accept: */* and Authorization: ApiKey <key>.
    # The token endpoint returns a plain-text JWT (not JSON).
    req = urllib.request.Request(
        BASE + TOKEN_PATH,
        method="POST",
        headers={"Accept": "*/*", "Authorization": "ApiKey " + key},
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        token = response.read().decode("utf-8").strip()
    if not token or "." not in token:
        raise ValueError("token endpoint did not return a JWT")
    return token


def api_get(path, token, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=45) as response:
        return json.loads(response.read().decode("utf-8"))


def first(mapping, *keys):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def number(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def duration_seconds(item):
    """Garmin Personal API 'duration' is in seconds; *Ms fields are milliseconds."""
    for key in ("durationMs", "elapsedDurationMs", "movingDurationMs"):
        value = number(item.get(key))
        if value is not None:
            return round(value / 1000)
    for key in ("duration", "elapsedDuration", "movingDuration"):
        value = number(item.get(key))
        if value is not None:
            # Guard against a ms value arriving in a seconds-named field.
            return round(value / 1000) if value > 100000 else round(value)
    return None


def normalize_activities(payload):
    items = payload if isinstance(payload, list) else (
        payload.get("activities") or payload.get("activityList") or payload.get("results") or []
        if isinstance(payload, dict) else []
    )
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = first(item, "startTimeLocal", "startTime", "startDateLocal", "startDate")
        dist = number(first(item, "distance", "distanceMeters", "totalDistance"))
        dur = duration_seconds(item)
        speed = number(first(item, "averageSpeed", "avgSpeed"))
        pace = round(1000 / speed) if speed and speed > 0 else None
        if pace is None and dur and dist and dist > 0:
            pace = round(dur / (dist / 1000))
        out.append({
            "id": first(item, "activityId", "id"),
            "date": str(start)[:10] if start else None,
            "title": first(item, "activityName", "activityNameLocalized", "description", "name") or "未命名活动",
            "km": round(dist / 1000, 2) if dist is not None else None,
            "sec": dur,
            "paceSec": pace,
            "elev": number(first(item, "elevationGain", "totalElevationGain", "gain")),
            "kcal": number(first(item, "calories", "kcalConsumed", "totalCalories")),
        })
    return out


def normalize_vo2(payload):
    items = payload if isinstance(payload, list) else (
        payload.get("maxMetList") or payload.get("vo2MaxList") or payload.get("dailyValues") or payload.get("values") or []
        if isinstance(payload, dict) else []
    )
    out = []

    def extract(entry):
        """Return (date, value) from a VO2 day entry, handling nested sport objects."""
        if not isinstance(entry, dict):
            return None, None
        day = first(entry, "calendarDate", "date", "localDate", "forDate")
        val = number(first(entry, "vo2Max", "vo2max", "vo2MaxPreciseValue", "vo2MaxValue", "maxMet", "value"))
        if day and val is not None:
            return day, val
        # Nested form: {"generic": {...}, "cycling": None}
        for sport in ("generic", "running", "cycling"):
            nested = entry.get(sport)
            if isinstance(nested, dict):
                nday = first(nested, "calendarDate", "date", "localDate", "forDate") or day
                nval = number(first(nested, "vo2MaxPreciseValue", "vo2MaxValue", "vo2Max", "vo2max", "value", "maxMet"))
                if nday and nval is not None:
                    return nday, nval
        return day, None

    for item in items:
        day, val = extract(item)
        if day and val is not None:
            out.append({"date": str(day)[:10], "value": round(val, 2)})
    return sorted(out, key=lambda x: x["date"])


def normalize_hrv(payload):
    """Extract nightly HRV values from the daily HRV response."""
    summaries = []
    if isinstance(payload, dict):
        summaries = payload.get("hrvSummaries") or []
    elif isinstance(payload, list):
        summaries = payload
    out = []
    for item in summaries:
        if not isinstance(item, dict):
            continue
        day = first(item, "calendarDate", "date", "localDate")
        val = number(first(item, "hrvValue", "lastNightHrv", "lastNightAVG", "avgHrv", "value"))
        if day and val is not None:
            out.append({"date": str(day)[:10], "value": round(val, 1)})
    return sorted(out, key=lambda x: x["date"])


def list_count(payload):
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("activities", "activityList", "results", "maxMetList", "vo2MaxList", "values"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
    return 0


def main():
    key = os.environ.get("GARMIN_KEY", "").strip()
    if not key or "REPLACE" in key.upper():
        raise SystemExit("ERROR: GARMIN_KEY secret not configured")

    token = get_token(key)
    end = dt.date.today()
    start = end - dt.timedelta(days=180)
    s, e = start.isoformat(), end.isoformat()

    acts_raw = api_get("/activitylist-service/activities/search/activities", token, {"start": 0, "limit": 100})
    vo2_raw = api_get("/metrics-service/metrics/maxmet/daily/" + s + "/" + e, token)
    hrv_raw = api_get("/hrv-service/hrv/daily/" + s + "/" + e, token)

    activities = [a for a in normalize_activities(acts_raw) if a["km"] is not None and a["sec"] is not None]
    vo2 = normalize_vo2(vo2_raw)

    # Lightweight shape diagnostics (field names only, no values) to aid debugging.
    def shape(payload):
        if isinstance(payload, list):
            return "list[%d] keys=%s" % (len(payload), list(payload[0].keys()) if payload and isinstance(payload[0], dict) else [])
        if isinstance(payload, dict):
            return "dict keys=%s" % list(payload.keys())
        return type(payload).__name__
    hrv = normalize_hrv(hrv_raw)
    # Diagnostic: HRV summary field names (no values) to verify mapping.
    hs = hrv_raw.get("hrvSummaries") if isinstance(hrv_raw, dict) else None
    if isinstance(hs, list) and hs and isinstance(hs[0], dict):
        print("HRV_KEYS=%s" % list(hs[0].keys()))
    data = {
        "updatedAt": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds"),
        "source": "garmin_personal_api",
        "activities": activities,
        "vo2": vo2,
        "hrv": hrv,
        "rawCounts": {
            "activities": list_count(acts_raw),
            "vo2": list_count(vo2_raw),
            "hrv": list_count(hrv_raw),
        },
    }
    with open(OUT, "w", encoding="utf-8") as handle:
        handle.write("window.GARMIN_DATA = " + json.dumps(data, ensure_ascii=False) + ";\n")
    print("OK activities=%d vo2=%d hrv=%d" % (len(activities), len(vo2), len(hrv)))


if __name__ == "__main__":
    main()
