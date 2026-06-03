"""Daily refresh scheduler for the heat forecast application."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import logging
import os
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.forecast import run_forecast_pipeline
from app.map_builder import run_map_pipeline


LOGGER = logging.getLogger(__name__)
SCHEDULER: BackgroundScheduler | None = None
LAST_RUN: str | None = None
LAST_STATUS: str = "not_started"


def refresh_forecast(
    data_dir: str | Path = "data",
    cache_dir: str | Path = "cache",
    output_dir: str | Path = "output",
    force_model_selection: bool = False,
) -> dict[str, Any]:
    """Run model + map refresh once."""
    global LAST_RUN, LAST_STATUS
    LOGGER.info("Starting heat forecast refresh")
    forecast = run_forecast_pipeline(data_dir, cache_dir, output_dir, force_model_selection=force_model_selection)
    try:
        run_map_pipeline(data_dir, cache_dir, output_dir)
    except Exception as exc:
        LOGGER.exception("Map refresh failed: %s", exc)

    LAST_RUN = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    LAST_STATUS = str(forecast.get("status", "unknown"))
    LOGGER.info("Heat forecast refresh completed with status=%s", LAST_STATUS)
    return forecast


def start_scheduler(
    data_dir: str | Path = "data",
    cache_dir: str | Path = "cache",
    output_dir: str | Path = "output",
) -> BackgroundScheduler:
    """Start APScheduler daily refresh at 06:00 America/Los_Angeles."""
    global SCHEDULER
    if SCHEDULER and SCHEDULER.running:
        return SCHEDULER

    tz = os.getenv("TZ", "America/Los_Angeles")
    scheduler = BackgroundScheduler(timezone=tz)
    scheduler.add_job(
        refresh_forecast,
        CronTrigger(hour=6, minute=0, timezone=tz),
        kwargs={"data_dir": data_dir, "cache_dir": cache_dir, "output_dir": output_dir},
        id="daily_heat_forecast_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    SCHEDULER = scheduler
    LOGGER.info("Scheduler started for daily 06:00 %s refresh", tz)
    return scheduler


def stop_scheduler() -> None:
    global SCHEDULER
    if SCHEDULER and SCHEDULER.running:
        SCHEDULER.shutdown(wait=False)
    SCHEDULER = None
