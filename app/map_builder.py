"""Folium map generation for heat-death ZIP aggregates and LVMPD context layer."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import html
import json
import os
import time
from typing import Any

import folium
from folium.plugins import MarkerCluster
import numpy as np
import pandas as pd
import requests

from app.data_loader import get_zip_counts


LAS_VEGAS_CENTER = [36.1716, -115.1391]
LVMPD_HOMICIDE_ITEM_ID = "aced898d483c4dabaf274cb335c491c3"
USER_AGENT = "heat-forecast-dashboard/1.0 (self-hosted public-health dashboard)"

# Approximate ZIP centroids for common Las Vegas / Clark County ZIPs. The
# persistent cache and Nominatim remain the primary path; this fallback prevents
# first-run failures and avoids exact-address geocoding.
ZIP_FALLBACK_CENTROIDS = {
    "89002": (35.9980, -114.9610),
    "89005": (35.9782, -114.8345),
    "89011": (36.0800, -114.9700),
    "89012": (36.0140, -115.0480),
    "89014": (36.0630, -115.0520),
    "89015": (36.0390, -114.9810),
    "89030": (36.2130, -115.1240),
    "89031": (36.2620, -115.1540),
    "89032": (36.2170, -115.1720),
    "89044": (35.9320, -115.1100),
    "89052": (35.9800, -115.1090),
    "89074": (36.0370, -115.0830),
    "89081": (36.2560, -115.1170),
    "89084": (36.3040, -115.1800),
    "89086": (36.2940, -115.1160),
    "89101": (36.1720, -115.1260),
    "89102": (36.1450, -115.1720),
    "89103": (36.1130, -115.2120),
    "89104": (36.1500, -115.1070),
    "89106": (36.1810, -115.1620),
    "89107": (36.1710, -115.2090),
    "89108": (36.2030, -115.2230),
    "89109": (36.1260, -115.1650),
    "89110": (36.1730, -115.0490),
    "89113": (36.0640, -115.2590),
    "89115": (36.2440, -115.0610),
    "89117": (36.1430, -115.2790),
    "89118": (36.0810, -115.2120),
    "89119": (36.0870, -115.1510),
    "89120": (36.0760, -115.0950),
    "89121": (36.1200, -115.0920),
    "89122": (36.1050, -115.0360),
    "89123": (36.0330, -115.1540),
    "89128": (36.1970, -115.2650),
    "89129": (36.2330, -115.2870),
    "89130": (36.2490, -115.2320),
    "89131": (36.3090, -115.2450),
    "89134": (36.2030, -115.3150),
    "89135": (36.1080, -115.3300),
    "89138": (36.1690, -115.3610),
    "89139": (36.0340, -115.2130),
    "89141": (35.9870, -115.2050),
    "89142": (36.1480, -115.0360),
    "89143": (36.3180, -115.2920),
    "89144": (36.1780, -115.3230),
    "89145": (36.1680, -115.2610),
    "89146": (36.1410, -115.2260),
    "89147": (36.1110, -115.2810),
    "89148": (36.0650, -115.3020),
    "89149": (36.2890, -115.2900),
    "89156": (36.1880, -115.0150),
    "89161": (36.0880, -115.0000),
    "89166": (36.3370, -115.3570),
    "89169": (36.1240, -115.1380),
    "89178": (36.0000, -115.3050),
    "89179": (35.9640, -115.2440),
    "89183": (35.9960, -115.1580),
}


def _cache_path(cache_dir: str | Path) -> Path:
    return Path(cache_dir) / "heat_zip_geocode_cache.csv"


def _load_geocode_cache(cache_dir: str | Path) -> pd.DataFrame:
    path = _cache_path(cache_dir)
    if not path.exists():
        return pd.DataFrame(columns=["zip_code", "lat", "lon", "display_name"])
    try:
        df = pd.read_csv(path, dtype={"zip_code": str})
        for col in ["lat", "lon"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        return df.dropna(subset=["zip_code", "lat", "lon"]).drop_duplicates("zip_code", keep="last")
    except Exception:
        return pd.DataFrame(columns=["zip_code", "lat", "lon", "display_name"])


def _save_geocode_cache(cache_dir: str | Path, cache: pd.DataFrame) -> None:
    path = _cache_path(cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    cache.drop_duplicates("zip_code", keep="last").sort_values("zip_code").to_csv(path, index=False)


def _geocode_zip(zip_code: str, cache: pd.DataFrame) -> tuple[float | None, float | None, str | None]:
    existing = cache[cache["zip_code"].astype(str) == str(zip_code)]
    if not existing.empty:
        row = existing.iloc[-1]
        return float(row["lat"]), float(row["lon"]), str(row.get("display_name", ""))

    if zip_code in ZIP_FALLBACK_CENTROIDS:
        lat, lon = ZIP_FALLBACK_CENTROIDS[zip_code]
        return lat, lon, f"ZIP {zip_code} fallback centroid"

    # Runtime external geocoding is disabled by default for production latency
    # and reliability. Set ENABLE_RUNTIME_GEOCODING=true to geocode new ZIPs
    # once and persist them to cache.
    if os.getenv("ENABLE_RUNTIME_GEOCODING", "false").lower() != "true":
        return None, None, None

    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"postalcode": zip_code, "country": "USA", "format": "json", "limit": 1},
            headers={"User-Agent": USER_AGENT},
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        if payload:
            row = payload[0]
            return float(row["lat"]), float(row["lon"]), row.get("display_name", f"ZIP {zip_code}")
    except Exception:
        return None, None, None

    return None, None, None


def geocode_zip_counts(zip_counts: pd.DataFrame, cache_dir: str | Path = "cache") -> pd.DataFrame:
    cache = _load_geocode_cache(cache_dir)
    new_rows: list[dict[str, Any]] = []
    geocoded: list[dict[str, Any]] = []

    for row in zip_counts.itertuples(index=False):
        zip_code = str(row.zip_code)
        lat, lon, display_name = _geocode_zip(zip_code, cache)
        if lat is None or lon is None:
            continue
        geocoded.append({**row._asdict(), "lat": lat, "lon": lon, "display_name": display_name})
        if cache[cache["zip_code"].astype(str) == zip_code].empty:
            new_rows.append({"zip_code": zip_code, "lat": lat, "lon": lon, "display_name": display_name})
            # Be polite if we had to call Nominatim rather than fallback/cache.
            if zip_code not in ZIP_FALLBACK_CENTROIDS:
                time.sleep(1.0)

    if new_rows:
        new_df = pd.DataFrame(new_rows)
        cache = new_df if cache.empty else pd.concat([cache, new_df], ignore_index=True)
        _save_geocode_cache(cache_dir, cache)

    return pd.DataFrame(geocoded)


def get_arcgis_item_metadata(item_id: str) -> dict[str, Any]:
    roots = ["https://www.arcgis.com", "https://gisday23.maps.arcgis.com"]
    last_error: Any = None
    for root in roots:
        try:
            url = f"{root}/sharing/rest/content/items/{item_id}"
            response = requests.get(url, params={"f": "json"}, timeout=8)
            response.raise_for_status()
            payload = response.json()
            if payload.get("url"):
                return payload
            last_error = payload
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"Could not retrieve ArcGIS item metadata: {last_error}")


def query_arcgis_feature_layer_geojson(service_url: str, layer_id: int = 0, max_records: int = 10000) -> list[dict[str, Any]]:
    layer_url = service_url.rstrip("/") + f"/{layer_id}/query"
    all_features: list[dict[str, Any]] = []
    offset = 0
    batch_size = 2000
    while offset < max_records:
        params = {
            "where": "1=1",
            "outFields": "*",
            "returnGeometry": "true",
            "f": "geojson",
            "resultOffset": offset,
            "resultRecordCount": batch_size,
        }
        response = requests.get(layer_url, params=params, timeout=15)
        response.raise_for_status()
        payload = response.json()
        features = payload.get("features", [])
        if not features:
            break
        all_features.extend(features)
        if len(features) < batch_size:
            break
        offset += batch_size
    return all_features


def _arcgis_features_to_dataframe(features: list[dict[str, Any]]) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for feature in features:
        props = dict(feature.get("properties") or {})
        geom = feature.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if len(coords) >= 2:
            props["lon"] = coords[0]
            props["lat"] = coords[1]
        rows.append(props)
    return pd.DataFrame(rows)


def _convert_possible_arcgis_date(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce")
    if numeric.notna().mean() > 0.5 and numeric.dropna().median() > 1_000_000_000:
        return pd.to_datetime(numeric, unit="ms", errors="coerce").dt.tz_localize(None)
    return pd.to_datetime(series, errors="coerce").dt.tz_localize(None)


def _infer_date_column(df: pd.DataFrame) -> str | None:
    candidates = [c for c in df.columns if any(token in c.lower() for token in ["date", "occur", "report"])]
    best_col = None
    best_count = -1
    for col in candidates:
        converted = _convert_possible_arcgis_date(df[col])
        count = int(converted.notna().sum())
        if count > best_count:
            best_col = col
            best_count = count
    return best_col


def load_lvmpd_homicides() -> pd.DataFrame:
    metadata = get_arcgis_item_metadata(LVMPD_HOMICIDE_ITEM_ID)
    service_url = metadata.get("url")
    if not service_url:
        return pd.DataFrame()
    features = query_arcgis_feature_layer_geojson(service_url)
    df = _arcgis_features_to_dataframe(features)
    if df.empty:
        return df
    date_col = _infer_date_column(df)
    if not date_col:
        return pd.DataFrame()
    df["homicide_date"] = _convert_possible_arcgis_date(df[date_col])
    df = df.dropna(subset=["homicide_date", "lat", "lon"]).copy()
    df["lat"] = pd.to_numeric(df["lat"], errors="coerce")
    df["lon"] = pd.to_numeric(df["lon"], errors="coerce")
    return df.dropna(subset=["lat", "lon"])


def _base_map() -> folium.Map:
    m = folium.Map(location=LAS_VEGAS_CENTER, zoom_start=10, control_scale=True, tiles=None)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
        attr="Esri World Street Map",
        name="Street map",
        overlay=False,
        control=True,
    ).add_to(m)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Esri World Imagery",
        name="Satellite imagery",
        overlay=False,
        control=True,
    ).add_to(m)
    return m


def _add_heat_zip_layer(m: folium.Map, zip_points: pd.DataFrame) -> None:
    layer = folium.FeatureGroup(name="Heat-related deaths by ZIP centroid", show=True)
    if zip_points.empty:
        folium.Marker(
            LAS_VEGAS_CENTER,
            tooltip="No ZIP-level heat-death data available",
            popup="No ZIP-level heat-death data available for this run.",
        ).add_to(layer)
        layer.add_to(m)
        return

    max_count = max(float(zip_points["heat_death_count"].max()), 1.0)
    for row in zip_points.itertuples(index=False):
        count = int(row.heat_death_count)
        radius = 5 + 22 * np.sqrt(count / max_count)
        popup = (
            f"<b>Heat-related deaths by ZIP</b><br>"
            f"ZIP: {html.escape(str(row.zip_code))}<br>"
            f"Aggregate deaths: {count}<br>"
            f"First source date: {pd.to_datetime(row.first_death_date).date()}<br>"
            f"Last source date: {pd.to_datetime(row.last_death_date).date()}"
        )
        folium.CircleMarker(
            location=[float(row.lat), float(row.lon)],
            radius=float(radius),
            fill=True,
            fill_opacity=0.55,
            opacity=0.8,
            popup=popup,
            tooltip=f"ZIP {row.zip_code}: {count} heat-related deaths",
        ).add_to(layer)
    layer.add_to(m)


def _add_homicide_layer(m: folium.Map, forecast_output: dict[str, Any]) -> None:
    try:
        homicides = load_lvmpd_homicides()
    except Exception:
        homicides = pd.DataFrame()

    if homicides.empty:
        return

    start = pd.to_datetime(forecast_output.get("forecast_window_start"), errors="coerce")
    end = pd.to_datetime(forecast_output.get("forecast_window_end"), errors="coerce")

    all_layer = MarkerCluster(name="All LVMPD public homicide points").add_to(m)
    window_layer = folium.FeatureGroup(name="LVMPD homicides inside forecast window", show=True)

    for row in homicides.itertuples(index=False):
        hdate = pd.to_datetime(getattr(row, "homicide_date"), errors="coerce")
        if pd.isna(hdate):
            continue
        inside = pd.notna(start) and pd.notna(end) and start <= hdate <= end
        popup = f"<b>LVMPD public homicide record</b><br>Date: {hdate.date()}"
        marker = folium.CircleMarker(
            location=[float(getattr(row, "lat")), float(getattr(row, "lon"))],
            radius=5 if inside else 3,
            fill=True,
            fill_opacity=0.75 if inside else 0.35,
            opacity=0.9,
            popup=popup,
            tooltip=("Forecast-window homicide" if inside else "LVMPD homicide"),
        )
        if inside:
            marker.add_to(window_layer)
        else:
            marker.add_to(all_layer)
    window_layer.add_to(m)


def build_map(
    cases: pd.DataFrame,
    forecast_output: dict[str, Any],
    output_path: str | Path = "output/map.html",
    cache_dir: str | Path = "cache",
) -> Path:
    """Build the interactive map and return the written HTML path."""
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    m = _base_map()

    zip_counts = get_zip_counts(cases)
    zip_points = geocode_zip_counts(zip_counts, cache_dir=cache_dir)
    _add_heat_zip_layer(m, zip_points)
    _add_homicide_layer(m, forecast_output)

    folium.LayerControl(collapsed=False).add_to(m)
    m.save(str(output))
    return output


def build_error_map(output_path: str | Path = "output/map.html", message: str = "Map unavailable") -> Path:
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    m = _base_map()
    folium.Marker(LAS_VEGAS_CENTER, tooltip="Map unavailable", popup=html.escape(message)).add_to(m)
    folium.LayerControl(collapsed=False).add_to(m)
    m.save(str(output))
    return output


def run_map_pipeline(data_dir: str | Path = "data", cache_dir: str | Path = "cache", output_dir: str | Path = "output") -> Path:
    from app.data_loader import load_all

    output_path = Path(output_dir) / "map.html"
    try:
        loaded = load_all(data_dir)
        forecast_path = Path(output_dir) / "forecast_output.json"
        forecast_output = json.loads(forecast_path.read_text(encoding="utf-8")) if forecast_path.exists() else {}
        return build_map(loaded.cases, forecast_output, output_path, cache_dir)
    except Exception as exc:
        return build_error_map(output_path, f"Map generation failed: {exc}")
