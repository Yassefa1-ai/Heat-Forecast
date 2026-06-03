"""Forecast pipeline for heat-related deaths in Clark County / Las Vegas.

Implements feature engineering, count-model comparison, uncertainty intervals,
data freshness warnings, and the JSON output contract required by the app.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import warnings
from typing import Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import statsmodels.api as sm
from statsmodels.discrete.discrete_model import NegativeBinomial, Poisson
from statsmodels.discrete.count_model import ZeroInflatedNegativeBinomialP
from sklearn.model_selection import TimeSeriesSplit

from app.data_loader import LoadedData, load_all


warnings.filterwarnings("ignore", category=RuntimeWarning, module="statsmodels")
warnings.filterwarnings("ignore", category=UserWarning, module="statsmodels")
warnings.filterwarnings("ignore", message="Maximum Likelihood optimization failed")
warnings.filterwarnings("ignore", message="Inverting hessian failed")

ModelName = Literal["Poisson", "NegBin", "ZINB"]

TIMEZONE = os.getenv("TZ", "America/Los_Angeles")
LAS_VEGAS_LAT = 36.1716
LAS_VEGAS_LON = -115.1391
FORECAST_HORIZON_DAYS = 14
STALE_WARNING_DAYS = 21
FEATURE_COLUMNS = [
    "week_sin",
    "week_cos",
    "year_trend",
    "is_peak_season",
    "temp_max",
    "lag1_log",
]


@dataclass
class FitResult:
    model_name: ModelName
    result: Any
    aic: float
    bic: float
    mae_cv: float
    alpha: float


@dataclass
class PipelinePaths:
    data_dir: Path = Path("data")
    cache_dir: Path = Path("cache")
    output_dir: Path = Path("output")

    @property
    def forecast_json(self) -> Path:
        return self.output_dir / "forecast_output.json"

    @property
    def metadata_json(self) -> Path:
        return self.output_dir / "model_metadata.json"

    @property
    def model_selection_log(self) -> Path:
        return self.output_dir / "model_selection_log.jsonl"


class ForecastError(RuntimeError):
    pass


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_present_day() -> date:
    override = os.getenv("PRESENT_DAY_OVERRIDE", "").strip()
    if override:
        return pd.to_datetime(override).date()
    return datetime.now(ZoneInfo(TIMEZONE)).date()


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        if np.isnan(obj) or np.isinf(obj):
            return None
        return float(obj)
    if isinstance(obj, (datetime, pd.Timestamp)):
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    return obj


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, default=_json_safe), encoding="utf-8")
    tmp_path.replace(path)


def read_forecast_json(output_dir: str | Path = "output") -> dict[str, Any]:
    path = Path(output_dir) / "forecast_output.json"
    if not path.exists():
        return {
            "status": "error",
            "message": "forecast_output.json has not been generated yet.",
            "generated_at": utc_now_iso(),
        }
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "status": "error",
            "message": f"forecast_output.json exists but could not be read: {exc}",
            "generated_at": utc_now_iso(),
        }


def _load_previous_metadata(paths: PipelinePaths) -> dict[str, Any]:
    if not paths.metadata_json.exists():
        return {}
    try:
        return json.loads(paths.metadata_json.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _append_model_selection_log(paths: PipelinePaths, row: dict[str, Any]) -> None:
    paths.output_dir.mkdir(parents=True, exist_ok=True)
    with paths.model_selection_log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, default=_json_safe) + "\n")


def _temperature_cache_path(cache_dir: Path) -> Path:
    return cache_dir / "temperature_daily_lv.csv"


def _fetch_open_meteo_daily(start: date, end: date, forecast: bool) -> pd.DataFrame:
    if start > end:
        return pd.DataFrame(columns=["date", "temp_max"])

    if forecast:
        url = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude": LAS_VEGAS_LAT,
            "longitude": LAS_VEGAS_LON,
            "daily": "temperature_2m_max",
            "temperature_unit": "fahrenheit",
            "timezone": TIMEZONE,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }
    else:
        url = "https://archive-api.open-meteo.com/v1/archive"
        params = {
            "latitude": LAS_VEGAS_LAT,
            "longitude": LAS_VEGAS_LON,
            "daily": "temperature_2m_max",
            "temperature_unit": "fahrenheit",
            "timezone": TIMEZONE,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }

    response = requests.get(url, params=params, timeout=20)
    response.raise_for_status()
    payload = response.json()
    daily = payload.get("daily", {})
    dates = daily.get("time", [])
    temps = daily.get("temperature_2m_max", [])
    if not dates:
        return pd.DataFrame(columns=["date", "temp_max"])
    return pd.DataFrame({"date": pd.to_datetime(dates), "temp_max": pd.to_numeric(temps, errors="coerce")})


def load_temperature_series(
    start: date,
    end: date,
    cache_dir: str | Path = "cache",
    present_day: date | None = None,
) -> pd.DataFrame:
    """Load/fetch Las Vegas daily max temperature, using a persistent cache.

    Open-Meteo is free and keyless. If network access fails, the function returns
    whatever is in cache; if cache is empty, callers fill with climatology/proxy
    values so the forecast still returns valid JSON.
    """
    cache_path = _temperature_cache_path(Path(cache_dir))
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    present = present_day or get_present_day()

    cached = pd.DataFrame(columns=["date", "temp_max"])
    if cache_path.exists():
        try:
            cached = pd.read_csv(cache_path)
            cached["date"] = pd.to_datetime(cached["date"], errors="coerce")
            cached["temp_max"] = pd.to_numeric(cached["temp_max"], errors="coerce")
            cached = cached.dropna(subset=["date"]).drop_duplicates("date", keep="last")
        except Exception:
            cached = pd.DataFrame(columns=["date", "temp_max"])

    target_dates = pd.date_range(start=start, end=end, freq="D")
    cached_dates = set(cached["date"].dt.normalize().dt.date.tolist()) if not cached.empty else set()
    missing_dates = [d.date() for d in target_dates if d.date() not in cached_dates]

    fetched_parts: list[pd.DataFrame] = []
    if missing_dates:
        hist_missing = [d for d in missing_dates if d < present]
        future_missing = [d for d in missing_dates if d >= present]
        try:
            if hist_missing:
                fetched_parts.append(_fetch_open_meteo_daily(min(hist_missing), max(hist_missing), forecast=False))
            if future_missing:
                fetched_parts.append(_fetch_open_meteo_daily(min(future_missing), max(future_missing), forecast=True))
        except Exception:
            # Network/API failures should degrade the covariate, not the app.
            fetched_parts = []

    if fetched_parts:
        cached = pd.concat([cached, *fetched_parts], ignore_index=True)
        cached["date"] = pd.to_datetime(cached["date"], errors="coerce").dt.normalize()
        cached["temp_max"] = pd.to_numeric(cached["temp_max"], errors="coerce")
        cached = cached.dropna(subset=["date"]).drop_duplicates("date", keep="last")
        cached.sort_values("date").to_csv(cache_path, index=False)

    out = cached[(cached["date"] >= pd.Timestamp(start)) & (cached["date"] <= pd.Timestamp(end))].copy()
    return out.sort_values("date")


def _historical_temperature_proxy(cases: pd.DataFrame) -> pd.DataFrame:
    """Fallback weekly proxy from the source Temperature field when API is absent.

    The case-level Temperature field is not ideal for causal weather modelling,
    but it is better than dropping the covariate entirely. Values are aggregated
    weekly and then climatology-filled in prepare_weekly_training_data().
    """
    if cases.empty or "temperature" not in cases.columns:
        return pd.DataFrame(columns=["week_ending", "temp_max"])
    temp_cases = cases.dropna(subset=["temperature"]).copy()
    if temp_cases.empty:
        return pd.DataFrame(columns=["week_ending", "temp_max"])
    temp_cases["week_ending"] = temp_cases["date"] + pd.to_timedelta(6 - temp_cases["date"].dt.weekday, unit="D")
    return (
        temp_cases.groupby("week_ending")["temperature"]
        .max()
        .rename("temp_max")
        .reset_index()
    )


def _weekly_temperature_from_daily(daily_temp: pd.DataFrame) -> pd.DataFrame:
    if daily_temp.empty:
        return pd.DataFrame(columns=["week_ending", "temp_max"])
    df = daily_temp.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df["week_ending"] = df["date"] + pd.to_timedelta(6 - df["date"].dt.weekday, unit="D")
    return df.groupby("week_ending")["temp_max"].max().reset_index()


def add_time_features(df: pd.DataFrame, min_year: int | None = None) -> pd.DataFrame:
    out = df.copy()
    out["week_ending"] = pd.to_datetime(out["week_ending"]).dt.normalize()
    iso_week = out["week_ending"].dt.isocalendar().week.astype(int)
    out["week_of_year"] = iso_week
    out["week_sin"] = np.sin(2 * np.pi * iso_week / 52.1775)
    out["week_cos"] = np.cos(2 * np.pi * iso_week / 52.1775)
    base_year = int(min_year if min_year is not None else out["week_ending"].dt.year.min())
    out["year_trend"] = out["week_ending"].dt.year.astype(int) - base_year
    out["is_peak_season"] = out["week_ending"].dt.month.isin([6, 7, 8, 9]).astype(int)
    return out


def prepare_weekly_training_data(loaded: LoadedData, present_day: date, cache_dir: str | Path) -> pd.DataFrame:
    weekly = loaded.weekly.copy()
    if weekly.empty:
        raise ForecastError("No weekly data available after loading source files.")

    weekly["week_ending"] = pd.to_datetime(weekly["week_ending"]).dt.normalize()
    max_death = loaded.max_death_date
    if max_death is not None:
        # Exclude the week that contains the max source date unless the source
        # date itself is Sunday; otherwise that week is incomplete.
        max_date = pd.to_datetime(max_death).normalize()
        last_complete = max_date if max_date.weekday() == 6 else max_date - pd.to_timedelta(max_date.weekday() + 1, unit="D")
        weekly = weekly[weekly["week_ending"] <= last_complete].copy()

    if len(weekly) < 24:
        raise ForecastError("At least 24 complete weekly observations are required for model fitting.")

    temp_start = pd.to_datetime(weekly["week_ending"].min()).date() - timedelta(days=6)
    temp_end = present_day + timedelta(days=FORECAST_HORIZON_DAYS + 7)
    daily_temp = load_temperature_series(temp_start, temp_end, cache_dir, present_day=present_day)
    weekly_temp = _weekly_temperature_from_daily(daily_temp)

    if weekly_temp.empty:
        weekly_temp = _historical_temperature_proxy(loaded.cases)

    train = weekly.merge(weekly_temp, on="week_ending", how="left")
    train = add_time_features(train)

    # Fill temperature by same-week-of-year climatology, then global median, then
    # Las Vegas warm-season neutral fallback.
    train["temp_max"] = pd.to_numeric(train["temp_max"], errors="coerce")
    clim = train.groupby("week_of_year")["temp_max"].transform("median")
    train["temp_max"] = train["temp_max"].fillna(clim)
    train["temp_max"] = train["temp_max"].fillna(train["temp_max"].median())
    train["temp_max"] = train["temp_max"].fillna(85.0)

    train["lag1_count"] = train["heat_death_count"].shift(1).fillna(0.0)
    train["lag1_log"] = np.log1p(train["lag1_count"].astype(float))
    train["heat_death_count"] = train["heat_death_count"].astype(float)
    return train.reset_index(drop=True)


def _make_exog(df: pd.DataFrame) -> pd.DataFrame:
    X = df[FEATURE_COLUMNS].astype(float).copy()
    return sm.add_constant(X, has_constant="add")


def _zinb_infl_exog(df: pd.DataFrame) -> pd.DataFrame:
    return sm.add_constant(df[["is_peak_season"]].astype(float), has_constant="add")


def _fit_model(model_name: ModelName, train: pd.DataFrame) -> FitResult:
    y = train["heat_death_count"].astype(float)
    X = _make_exog(train)

    if model_name == "Poisson":
        model = Poisson(y, X)
        result = model.fit(disp=False, maxiter=200)
        alpha = 0.0
    elif model_name == "NegBin":
        model = NegativeBinomial(y, X)
        result = model.fit(disp=False, maxiter=300)
        alpha = _extract_alpha(result, default=0.5)
    elif model_name == "ZINB":
        model = ZeroInflatedNegativeBinomialP(
            endog=y,
            exog=X,
            exog_infl=_zinb_infl_exog(train),
            inflation="logit",
        )
        result = model.fit(disp=False, maxiter=300, method="bfgs")
        alpha = _extract_alpha(result, default=0.5)
    else:
        raise ValueError(f"Unsupported model: {model_name}")

    aic = float(getattr(result, "aic", np.inf))
    bic = float(getattr(result, "bic", np.inf)) if hasattr(result, "bic") else float(np.inf)
    return FitResult(model_name=model_name, result=result, aic=aic, bic=bic, mae_cv=float("inf"), alpha=max(float(alpha), 1e-6))


def _extract_alpha(result: Any, default: float = 0.5) -> float:
    params = getattr(result, "params", None)
    if params is None:
        return default
    try:
        if hasattr(params, "index") and "alpha" in params.index:
            return float(params.loc["alpha"])
        # statsmodels discrete NegativeBinomial usually stores alpha last.
        return float(np.asarray(params)[-1])
    except Exception:
        return default


def _predict_mean(fit: FitResult, df: pd.DataFrame) -> np.ndarray:
    X = _make_exog(df)
    if fit.model_name == "ZINB":
        pred = fit.result.predict(exog=X, exog_infl=_zinb_infl_exog(df), which="mean")
    else:
        pred = fit.result.predict(X)
    pred = np.asarray(pred, dtype=float)
    return np.clip(pred, 0.0, None)


def _cv_mae(model_name: ModelName, train: pd.DataFrame) -> float:
    n = len(train)
    splits = 4 if n >= 100 else 3
    test_size = max(4, min(12, n // 8))
    tscv = TimeSeriesSplit(n_splits=splits, test_size=test_size)
    errors: list[float] = []

    for train_idx, test_idx in tscv.split(train):
        fold_train = train.iloc[train_idx].copy()
        fold_test = train.iloc[test_idx].copy()
        try:
            fit = _fit_model(model_name, fold_train)
            pred = _predict_mean(fit, fold_test)
            actual = fold_test["heat_death_count"].to_numpy(dtype=float)
            errors.append(float(np.mean(np.abs(actual - pred))))
        except Exception:
            errors.append(float("inf"))
    return float(np.mean(errors)) if errors else float("inf")


def compare_models(train: pd.DataFrame) -> tuple[FitResult, list[dict[str, Any]]]:
    candidates: list[ModelName] = ["Poisson", "NegBin", "ZINB"]
    rows: list[dict[str, Any]] = []
    fits: list[FitResult] = []

    for name in candidates:
        try:
            fit = _fit_model(name, train)
            fit.mae_cv = _cv_mae(name, train)
            fits.append(fit)
            rows.append(
                {
                    "model": name,
                    "aic": fit.aic,
                    "bic": fit.bic,
                    "mae_cv": fit.mae_cv,
                    "alpha": fit.alpha,
                    "status": "ok",
                }
            )
        except Exception as exc:
            rows.append(
                {
                    "model": name,
                    "aic": None,
                    "bic": None,
                    "mae_cv": None,
                    "alpha": None,
                    "status": "error",
                    "message": str(exc),
                }
            )

    viable = [f for f in fits if np.isfinite(f.aic) and np.isfinite(f.mae_cv)]
    if not viable:
        raise ForecastError("Poisson, Negative Binomial, and ZINB model fitting all failed.")

    # Primary: out-of-sample MAE. Tie-breakers: AIC, then BIC.
    best = sorted(viable, key=lambda f: (f.mae_cv, f.aic, f.bic))[0]
    return best, rows


def _prediction_interval(mu: float, fit: FitResult, alpha_level: float) -> tuple[float, float]:
    """Simulation-based count prediction intervals using model dispersion.

    This avoids adding scipy to requirements while still respecting Poisson vs.
    Negative Binomial variance behavior. A fixed seed keeps dashboard output
    stable for the same model/data run.
    """
    mu = max(float(mu), 1e-9)
    q_low = (1.0 - alpha_level) / 2.0
    q_high = 1.0 - q_low
    rng_seed = int(abs(hash((fit.model_name, round(mu, 4), round(fit.alpha, 6), alpha_level))) % (2**32 - 1))
    rng = np.random.default_rng(rng_seed)

    if fit.model_name == "Poisson" or fit.alpha <= 1e-6:
        draws = rng.poisson(mu, size=20000)
    else:
        dispersion = max(float(fit.alpha), 1e-6)
        size = 1.0 / dispersion
        prob = size / (size + mu)
        draws = rng.negative_binomial(size, prob, size=20000)

    return float(np.quantile(draws, q_low)), float(np.quantile(draws, q_high))


def _week_end_for_day(day: date) -> date:
    ts = pd.Timestamp(day)
    return (ts + pd.to_timedelta(6 - ts.weekday(), unit="D")).date()


def _forecast_segments(start_day: date, horizon_days: int) -> list[dict[str, Any]]:
    end_day = start_day + timedelta(days=horizon_days - 1)
    cursor = start_day
    segments: list[dict[str, Any]] = []
    while cursor <= end_day:
        week_end = _week_end_for_day(cursor)
        segment_end = min(week_end, end_day)
        days = (segment_end - cursor).days + 1
        segments.append({"week_ending": week_end, "segment_start": cursor, "segment_end": segment_end, "days_in_window": days})
        cursor = segment_end + timedelta(days=1)
    return segments


def _build_future_feature_row(
    week_ending: date,
    previous_count: float,
    min_year: int,
    temp_lookup: dict[date, float],
    temp_climatology: dict[int, float],
    fallback_temp: float,
) -> pd.DataFrame:
    row = pd.DataFrame({"week_ending": [pd.Timestamp(week_ending)]})
    row = add_time_features(row, min_year=min_year)
    woy = int(row.loc[0, "week_of_year"])
    temp_value = temp_lookup.get(week_ending)
    if temp_value is None or not np.isfinite(temp_value):
        temp_value = temp_climatology.get(woy, fallback_temp)
    row["temp_max"] = float(temp_value)
    row["lag1_log"] = math.log1p(max(float(previous_count), 0.0))
    return row


def _bridge_previous_count(
    fit: FitResult,
    train: pd.DataFrame,
    present_day: date,
    min_year: int,
    temp_lookup: dict[date, float],
    temp_climatology: dict[int, float],
    fallback_temp: float,
) -> float:
    last_row = train.iloc[-1]
    last_week_end = pd.to_datetime(last_row["week_ending"]).date()
    last_observed = float(last_row["heat_death_count"])
    elapsed_days = (present_day - last_week_end).days

    if elapsed_days <= 0:
        return last_observed

    next_week_end = last_week_end + timedelta(days=7)
    next_row = _build_future_feature_row(
        next_week_end,
        previous_count=last_observed,
        min_year=min_year,
        temp_lookup=temp_lookup,
        temp_climatology=temp_climatology,
        fallback_temp=fallback_temp,
    )
    next_prediction = float(_predict_mean(fit, next_row)[0])

    if elapsed_days > 7:
        # Fallback requested in the project spec: avoid recursively stepping
        # through every missing week. Interpolate directly from the last complete
        # observed week count toward the next-full-week model prediction.
        weight = min(1.0, max(0.0, elapsed_days / 7.0))
        return (1.0 - weight) * last_observed + weight * next_prediction

    # If the present day is within the next week, use a partial-week bridge.
    weight = min(1.0, max(0.0, elapsed_days / 7.0))
    return (1.0 - weight) * last_observed + weight * next_prediction


def make_forecast_json(
    loaded: LoadedData,
    train: pd.DataFrame,
    fit: FitResult,
    present_day: date,
    paths: PipelinePaths,
) -> dict[str, Any]:
    window_start = present_day
    window_end = present_day + timedelta(days=FORECAST_HORIZON_DAYS - 1)

    # Future temperature covariates for forecast weeks.
    temp_start = window_start - timedelta(days=7)
    temp_end = window_end + timedelta(days=7)
    daily_temp = load_temperature_series(temp_start, temp_end, paths.cache_dir, present_day=present_day)
    weekly_temp = _weekly_temperature_from_daily(daily_temp)
    temp_lookup = {
        pd.to_datetime(row.week_ending).date(): float(row.temp_max)
        for row in weekly_temp.itertuples(index=False)
        if pd.notna(row.temp_max)
    }

    temp_clim_series = train.groupby("week_of_year")["temp_max"].median()
    temp_climatology = {int(k): float(v) for k, v in temp_clim_series.dropna().items()}
    fallback_temp = float(train["temp_max"].median()) if train["temp_max"].notna().any() else 85.0
    min_year = int(train["week_ending"].dt.year.min())

    previous_count = _bridge_previous_count(
        fit=fit,
        train=train,
        present_day=present_day,
        min_year=min_year,
        temp_lookup=temp_lookup,
        temp_climatology=temp_climatology,
        fallback_temp=fallback_temp,
    )

    weekly_forecasts: list[dict[str, Any]] = []
    total_pred = 0.0
    total_80_low = total_80_high = 0.0
    total_95_low = total_95_high = 0.0

    for segment in _forecast_segments(window_start, FORECAST_HORIZON_DAYS):
        row = _build_future_feature_row(
            segment["week_ending"],
            previous_count=previous_count,
            min_year=min_year,
            temp_lookup=temp_lookup,
            temp_climatology=temp_climatology,
            fallback_temp=fallback_temp,
        )
        full_week_mu = float(_predict_mean(fit, row)[0])
        p80 = _prediction_interval(full_week_mu, fit, 0.80)
        p95 = _prediction_interval(full_week_mu, fit, 0.95)

        fraction = segment["days_in_window"] / 7.0
        predicted = full_week_mu * fraction
        ci80_low, ci80_high = p80[0] * fraction, p80[1] * fraction
        ci95_low, ci95_high = p95[0] * fraction, p95[1] * fraction

        weekly_forecasts.append(
            {
                "week_ending": segment["week_ending"].isoformat(),
                "days_in_window": int(segment["days_in_window"]),
                "predicted_count": round(predicted, 3),
                "ci_80_lower": round(ci80_low, 3),
                "ci_80_upper": round(ci80_high, 3),
                "ci_95_lower": round(ci95_low, 3),
                "ci_95_upper": round(ci95_high, 3),
            }
        )

        total_pred += predicted
        total_80_low += ci80_low
        total_80_high += ci80_high
        total_95_low += ci95_low
        total_95_high += ci95_high
        previous_count = full_week_mu

    data_last_updated = loaded.max_death_date.date() if loaded.max_death_date is not None else None
    staleness_days = (present_day - data_last_updated).days if data_last_updated else None

    payload = {
        "status": "ok",
        "generated_at": utc_now_iso(),
        "present_day": present_day.isoformat(),
        "forecast_window_start": window_start.isoformat(),
        "forecast_window_end": window_end.isoformat(),
        "data_last_updated": data_last_updated.isoformat() if data_last_updated else None,
        "data_staleness_days": int(staleness_days) if staleness_days is not None else None,
        "data_freshness_warning": (
            f"Warning: source data is {staleness_days} days stale. Forecasts may not reflect current conditions."
            if staleness_days is not None and staleness_days > STALE_WARNING_DAYS
            else None
        ),
        "model_used": fit.model_name,
        "model_aic": round(float(fit.aic), 3),
        "model_bic": round(float(fit.bic), 3) if np.isfinite(fit.bic) else None,
        "model_mae_cv": round(float(fit.mae_cv), 3),
        "weekly_forecasts": weekly_forecasts,
        "total_14day_predicted": round(total_pred, 3),
        "total_14day_ci_80": [round(total_80_low, 3), round(total_80_high, 3)],
        "total_14day_ci_95": [round(total_95_low, 3), round(total_95_high, 3)],
        "source_files": loaded.source_files,
        "total_cases_loaded": loaded.total_cases,
    }
    return payload


def write_degraded_forecast(paths: PipelinePaths, message: str, present_day: date | None = None) -> dict[str, Any]:
    present = present_day or get_present_day()
    payload = {
        "status": "error",
        "message": message,
        "generated_at": utc_now_iso(),
        "present_day": present.isoformat(),
        "forecast_window_start": present.isoformat(),
        "forecast_window_end": (present + timedelta(days=FORECAST_HORIZON_DAYS - 1)).isoformat(),
        "data_last_updated": None,
        "data_staleness_days": None,
        "model_used": None,
        "model_aic": None,
        "model_mae_cv": None,
        "weekly_forecasts": [],
        "total_14day_predicted": None,
        "total_14day_ci_80": [None, None],
        "total_14day_ci_95": [None, None],
    }
    _write_json(paths.forecast_json, payload)
    return payload


def run_forecast_pipeline(
    data_dir: str | Path = "data",
    cache_dir: str | Path = "cache",
    output_dir: str | Path = "output",
    force_model_selection: bool = False,
) -> dict[str, Any]:
    """Run the complete model pipeline and write forecast_output.json.

    Returns a valid JSON-compatible dict in both success and degraded failure
    cases. The map is generated by app.map_builder using this output.
    """
    paths = PipelinePaths(Path(data_dir), Path(cache_dir), Path(output_dir))
    paths.cache_dir.mkdir(parents=True, exist_ok=True)
    paths.output_dir.mkdir(parents=True, exist_ok=True)
    present_day = get_present_day()

    try:
        loaded = load_all(paths.data_dir)
        train = prepare_weekly_training_data(loaded, present_day, paths.cache_dir)

        previous = _load_previous_metadata(paths)
        previous_total = int(previous.get("total_cases_loaded", 0) or 0)
        previous_model = previous.get("selected_model")
        total_increase_ratio = (loaded.total_cases / previous_total) if previous_total else float("inf")
        should_select = force_model_selection or previous_model not in {"Poisson", "NegBin", "ZINB"} or total_increase_ratio > 1.10

        comparison_rows: list[dict[str, Any]] = []
        if should_select:
            fit, comparison_rows = compare_models(train)
            _append_model_selection_log(
                paths,
                {
                    "generated_at": utc_now_iso(),
                    "total_cases_loaded": loaded.total_cases,
                    "previous_total_cases_loaded": previous_total or None,
                    "selected_model": fit.model_name,
                    "selected_model_aic": fit.aic,
                    "selected_model_mae_cv": fit.mae_cv,
                    "candidates": comparison_rows,
                },
            )
        else:
            fit = _fit_model(previous_model, train)  # type: ignore[arg-type]
            fit.mae_cv = float(previous.get("model_mae_cv", np.nan))
            if not np.isfinite(fit.mae_cv):
                fit.mae_cv = _cv_mae(fit.model_name, train)

        payload = make_forecast_json(loaded, train, fit, present_day, paths)
        payload["model_selection_ran"] = bool(should_select)
        if comparison_rows:
            payload["model_comparison"] = comparison_rows

        _write_json(paths.forecast_json, payload)
        _write_json(
            paths.metadata_json,
            {
                "generated_at": payload["generated_at"],
                "selected_model": payload["model_used"],
                "model_aic": payload["model_aic"],
                "model_mae_cv": payload["model_mae_cv"],
                "total_cases_loaded": payload["total_cases_loaded"],
            },
        )
        return payload

    except Exception as exc:
        return write_degraded_forecast(paths, f"Forecast pipeline failed: {exc}", present_day=present_day)
