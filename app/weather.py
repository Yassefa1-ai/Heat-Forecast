"""Open-Meteo weather forecast helper for the dashboard.

No API key is required. The endpoint is intentionally small and defensive so a
weather API outage does not break the main heat forecast dashboard.
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

import requests


LAS_VEGAS_LAT = 36.1716
LAS_VEGAS_LON = -115.1391
TIMEZONE = "America/Los_Angeles"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


WEATHER_CODE_MAP: dict[int, tuple[str, str]] = {
    0: ("☀️", "Clear"),
    1: ("🌤️", "Mostly clear"),
    2: ("⛅", "Partly cloudy"),
    3: ("☁️", "Cloudy"),
    45: ("🌫️", "Fog"),
    48: ("🌫️", "Fog"),
    51: ("🌦️", "Light drizzle"),
    53: ("🌦️", "Drizzle"),
    55: ("🌧️", "Heavy drizzle"),
    56: ("🌧️", "Freezing drizzle"),
    57: ("🌧️", "Freezing drizzle"),
    61: ("🌦️", "Light rain"),
    63: ("🌧️", "Rain"),
    65: ("🌧️", "Heavy rain"),
    66: ("🌧️", "Freezing rain"),
    67: ("🌧️", "Freezing rain"),
    71: ("🌨️", "Light snow"),
    73: ("🌨️", "Snow"),
    75: ("❄️", "Heavy snow"),
    77: ("❄️", "Snow grains"),
    80: ("🌦️", "Rain showers"),
    81: ("🌧️", "Rain showers"),
    82: ("⛈️", "Heavy showers"),
    85: ("🌨️", "Snow showers"),
    86: ("❄️", "Snow showers"),
    95: ("⛈️", "Thunderstorm"),
    96: ("⛈️", "Thunderstorm"),
    99: ("⛈️", "Thunderstorm"),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _risk_label(high_temp: float | None) -> str:
    if high_temp is None:
        return "Unknown"
    if high_temp >= 110:
        return "Extreme"
    if high_temp >= 105:
        return "Very high"
    if high_temp >= 100:
        return "High"
    if high_temp >= 95:
        return "Elevated"
    return "Moderate"


def _risk_summary(days: list[dict[str, Any]]) -> str:
    highs = [d["temp_max_f"] for d in days if d.get("temp_max_f") is not None]
    if not highs:
        return "Weather forecast unavailable."
    hottest = max(highs)
    hot_days = sum(1 for value in highs if value >= 100)
    if hottest >= 110:
        return f"Extreme heat is expected, with a peak near {round(hottest)}°F."
    if hot_days:
        return f"{hot_days} of the next {len(highs)} days are expected to reach 100°F or hotter."
    return f"Temperatures are expected to peak near {round(hottest)}°F over the next {len(highs)} days."


@lru_cache(maxsize=8)
def get_weather_forecast_cached(cache_key: str) -> dict[str, Any]:
    """Fetch the next seven days of Las Vegas weather.

    cache_key should be a stable short time bucket such as YYYY-MM-DD-HH so the
    dashboard does not call Open-Meteo on every page load.
    """
    del cache_key
    params = {
        "latitude": LAS_VEGAS_LAT,
        "longitude": LAS_VEGAS_LON,
        "timezone": TIMEZONE,
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "forecast_days": 7,
        "daily": ",".join(
            [
                "weather_code",
                "temperature_2m_max",
                "temperature_2m_min",
                "precipitation_probability_max",
                "wind_speed_10m_max",
            ]
        ),
    }

    response = requests.get(OPEN_METEO_URL, params=params, timeout=12)
    response.raise_for_status()
    payload = response.json()
    daily = payload.get("daily", {})

    dates = daily.get("time", [])
    max_temps = daily.get("temperature_2m_max", [])
    min_temps = daily.get("temperature_2m_min", [])
    codes = daily.get("weather_code", [])
    rain_probs = daily.get("precipitation_probability_max", [])
    winds = daily.get("wind_speed_10m_max", [])

    days: list[dict[str, Any]] = []
    for index, forecast_date in enumerate(dates[:7]):
        code = int(codes[index]) if index < len(codes) and codes[index] is not None else -1
        icon, description = WEATHER_CODE_MAP.get(code, ("🌡️", "Forecast"))
        max_temp = float(max_temps[index]) if index < len(max_temps) and max_temps[index] is not None else None
        min_temp = float(min_temps[index]) if index < len(min_temps) and min_temps[index] is not None else None
        rain_prob = int(rain_probs[index]) if index < len(rain_probs) and rain_probs[index] is not None else None
        wind = float(winds[index]) if index < len(winds) and winds[index] is not None else None
        days.append(
            {
                "date": forecast_date,
                "label": datetime.fromisoformat(forecast_date).strftime("%a"),
                "icon": icon,
                "description": description,
                "temp_max_f": round(max_temp) if max_temp is not None else None,
                "temp_min_f": round(min_temp) if min_temp is not None else None,
                "precip_probability": rain_prob,
                "wind_mph": round(wind) if wind is not None else None,
                "heat_risk": _risk_label(max_temp),
            }
        )

    return {
        "status": "ok",
        "provider": "Open-Meteo",
        "generated_at": _utc_now_iso(),
        "summary": _risk_summary(days),
        "days": days,
    }


def get_weather_forecast() -> dict[str, Any]:
    """Return weather forecast JSON, degrading safely on API failure."""
    try:
        now = datetime.now(timezone.utc)
        cache_key = now.strftime("%Y-%m-%d-%H")
        return get_weather_forecast_cached(cache_key)
    except Exception as exc:
        return {
            "status": "error",
            "provider": "Open-Meteo",
            "generated_at": _utc_now_iso(),
            "summary": "Weather forecast is temporarily unavailable.",
            "message": str(exc),
            "days": [],
        }
