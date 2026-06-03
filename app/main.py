"""FastAPI application for the heat-death forecast dashboard."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, date
from zoneinfo import ZoneInfo
import logging
import math
import os
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from dotenv import load_dotenv

from app.forecast import read_forecast_json
from app.scheduler import refresh_forecast, start_scheduler, stop_scheduler
from app.weather import get_weather_forecast


load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
LOGGER = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", BASE_DIR / "data"))
CACHE_DIR = Path(os.getenv("CACHE_DIR", BASE_DIR / "cache"))
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", BASE_DIR / "output"))
TEMPLATE_DIR = Path(os.getenv("TEMPLATE_DIR", BASE_DIR / "templates"))
REFRESH_TOKEN = os.getenv("REFRESH_TOKEN", "")
PACIFIC_TZ = ZoneInfo(os.getenv("TZ", "America/Los_Angeles"))

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


MODEL_DESCRIPTIONS: dict[str, str] = {
    "Poisson": (
        "Poisson is a simple count model. It works best when weekly deaths are relatively stable "
        "and the variance is close to the average count."
    ),
    "NegBin": (
        "Negative Binomial is a count model that handles overdispersion. It is useful when weekly "
        "heat-death counts spike more than a simple Poisson model expects."
    ),
    "ZINB": (
        "Zero-Inflated Negative Binomial handles both summer spikes and many zero-count weeks. "
        "It is often a strong choice when off-season weeks have no deaths."
    ),
}


def _forecast_payload() -> dict[str, Any]:
    return read_forecast_json(OUTPUT_DIR)


def _latest_health() -> dict[str, Any]:
    payload = _forecast_payload()
    return {
        "status": "ok" if payload.get("status") == "ok" else "degraded",
        "last_run": payload.get("generated_at"),
        "data_staleness_days": payload.get("data_staleness_days"),
    }



def _format_human_date(value: Any) -> str:
    """Format YYYY-MM-DD as Friday, 29 May 2026."""
    if not value:
        return "n/a"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(str(value), "%Y-%m-%d")
        except ValueError:
            return str(value)
    return f"{parsed:%A}, {parsed.day} {parsed:%B} {parsed.year}"


def _format_pacific_datetime(value: Any) -> str:
    """Format UTC ISO timestamp as human-friendly Pacific time."""
    if not value:
        return "n/a"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=PACIFIC_TZ)
    pacific = parsed.astimezone(PACIFIC_TZ)
    hour = pacific.strftime("%I").lstrip("0") or "0"
    minute = pacific.strftime("%M")
    ampm = pacific.strftime("%p")
    # Uses PST/PDT automatically based on the date.
    tz_label = pacific.strftime("%Z") or "Pacific Time"
    return f"{pacific:%A}, {pacific.day} {pacific:%B} {pacific.year} at {hour}:{minute} {ampm} {tz_label}"


def _format_prediction(value: Any) -> str:
    """Display model counts in a user-friendly whole-number style.

    Rule requested: round up when the decimal portion is above .7; otherwise use
    a tilde to show proximity. Examples: 2.74 -> 3, 2.42 -> ~2.
    """
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(numeric):
        return "n/a"

    whole = math.floor(numeric)
    decimal = numeric - whole
    if decimal > 0.7:
        return str(math.ceil(numeric))
    return f"~{round(numeric)}"


def _format_interval(interval: Any) -> str:
    if not isinstance(interval, list | tuple) or len(interval) != 2:
        return "n/a"
    return f"{_format_prediction(interval[0])} – {_format_prediction(interval[1])}"


def require_refresh_token(authorization: str | None = Header(default=None)) -> None:
    if not REFRESH_TOKEN or REFRESH_TOKEN == "changeme":
        raise HTTPException(status_code=503, detail="REFRESH_TOKEN is not configured on the server.")
    expected = f"Bearer {REFRESH_TOKEN}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    start_scheduler(DATA_DIR, CACHE_DIR, OUTPUT_DIR)
    # Generate initial output if missing so the API is useful immediately.
    if not (OUTPUT_DIR / "forecast_output.json").exists():
        try:
            refresh_forecast(DATA_DIR, CACHE_DIR, OUTPUT_DIR, force_model_selection=True)
        except Exception as exc:
            LOGGER.exception("Initial refresh failed: %s", exc)
    yield
    stop_scheduler()


app = FastAPI(
    title="Las Vegas Heat-Related Death Forecast",
    version="1.1.0",
    lifespan=lifespan,
)


FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="heat" x1="0" x2="1" y1="0" y2="1">
      <stop offset="0%" stop-color="#f97316"/>
      <stop offset="100%" stop-color="#ef4444"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="14" fill="#0f172a"/>
  <circle cx="45" cy="18" r="9" fill="#facc15"/>
  <path d="M32 58s18-18.2 18-34A18 18 0 1 0 14 24c0 15.8 18 34 18 34z" fill="url(#heat)"/>
  <circle cx="32" cy="24" r="8" fill="#fff7ed"/>
  <path d="M20 44c5-4 10-4 15 0 4 3 8 3 12 0" fill="none" stroke="#38bdf8" stroke-width="4" stroke-linecap="round"/>
</svg>"""


@app.get("/favicon.svg", include_in_schema=False)
def favicon_svg() -> Response:
    return Response(content=FAVICON_SVG, media_type="image/svg+xml")


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    forecast = _forecast_payload()
    weather = get_weather_forecast()
    model_used = str(forecast.get("model_used") or "")
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "forecast": forecast,
            "weather": weather,
            "health": _latest_health(),
            "model_description": MODEL_DESCRIPTIONS.get(
                model_used,
                "The model is selected automatically by comparing count-model performance on historical data.",
            ),
            "format_prediction": _format_prediction,
            "format_interval": _format_interval,
            "format_human_date": _format_human_date,
            "format_pacific_datetime": _format_pacific_datetime,
        },
    )


@app.get("/api/forecast")
def api_forecast() -> JSONResponse:
    payload = _forecast_payload()
    return JSONResponse(content=payload, status_code=200)


@app.get("/api/weather")
def api_weather() -> JSONResponse:
    return JSONResponse(content=get_weather_forecast(), status_code=200)


@app.get("/map", response_class=HTMLResponse)
def map_html() -> Response:
    map_path = OUTPUT_DIR / "map.html"
    if not map_path.exists():
        fallback = "<html><body><h1>Map not generated yet</h1><p>Run /api/refresh or wait for the scheduled refresh.</p></body></html>"
        return HTMLResponse(fallback, status_code=200)
    return HTMLResponse(map_path.read_text(encoding="utf-8"), status_code=200)


@app.get("/health")
def health() -> dict[str, Any]:
    return _latest_health()


@app.post("/api/refresh")
def api_refresh(_: None = Depends(require_refresh_token)) -> JSONResponse:
    payload = refresh_forecast(DATA_DIR, CACHE_DIR, OUTPUT_DIR, force_model_selection=True)
    return JSONResponse(content=payload, status_code=200)
