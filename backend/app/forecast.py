import time

import httpx

URL = "https://api.open-meteo.com/v1/forecast"
FRESH_S = 30 * 60
STALE_S = 3 * 3600
_cache = {}


def _summarize(hourly):
    snow = sum(hourly["snowfall"][:24])
    tmin = min(hourly["temperature_2m"][:24])
    level = "high" if snow >= 2 else "medium" if snow >= 0.5 else "low"
    return {
        "available": True,
        "snow_cm_24h": round(snow, 1),
        "temp_min_c": round(tmin, 1),
        "level": level,
        "ice_risk": -3 <= tmin <= 1 and snow > 0,
    }


def get_forecast(city):
    now = time.time()
    hit = _cache.get(city.code)
    if hit and now - hit["ts"] < FRESH_S:
        return hit["data"]
    params = {
        "latitude": city.center[0],
        "longitude": city.center[1],
        "hourly": "snowfall,temperature_2m",
        "forecast_days": 2,
        "timezone": "auto",
    }
    try:
        r = httpx.get(URL, params=params, timeout=8)
        r.raise_for_status()
        data = _summarize(r.json()["hourly"])
    except Exception:
        if hit and now - hit["ts"] < STALE_S:
            return {**hit["data"], "stale": True}
        return {
            "available": False,
            "reason": "Прогноз недоступен. Автоплан не строится, план можно построить вручную.",
        }
    _cache[city.code] = {"ts": now, "data": data}
    return data
