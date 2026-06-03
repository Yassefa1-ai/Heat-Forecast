"""Data loading and aggregation for the Las Vegas heat-death forecast app.

This module intentionally keeps case-level PII out of downstream public outputs.
The internal dataframe may contain source columns needed for deduplication, but
helpers used by the API/map only expose aggregated counts and ZIP-level data.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable

import numpy as np
import pandas as pd


DATE_COL = "Date of Death"
CASE_COL = "Case #"
ZIP_COL = "incident_zip"


@dataclass(frozen=True)
class LoadedData:
    cases: pd.DataFrame
    daily: pd.DataFrame
    weekly: pd.DataFrame
    monthly: pd.DataFrame
    max_death_date: pd.Timestamp | None
    total_cases: int
    source_files: list[str]


def _normalize_name(path: Path) -> str:
    return re.sub(r"[^a-z0-9]+", "_", path.name.lower()).strip("_")


def _candidate_files(data_dir: Path) -> list[Path]:
    """Return supported heat/coroner source files sorted deterministically."""
    patterns = ["*.csv", "*.xlsx", "*.xls"]
    files: list[Path] = []
    for pattern in patterns:
        files.extend(data_dir.glob(pattern))

    supported: list[Path] = []
    for path in files:
        name = _normalize_name(path)
        if path.name.startswith("~$"):
            continue
        if "monthly_heat_death_timeseries" in name:
            continue
        if any(token in name for token in ["heat_related", "heat_deaths", "coroner"]):
            supported.append(path)

    return sorted(supported, key=lambda p: (p.stat().st_mtime, p.name))


def find_latest_source_files(data_dir: str | Path = "data") -> list[Path]:
    """Pick up current filenames and versioned alternatives automatically.

    Examples accepted:
    - Heat Related 2021-2024.csv
    - Heat_Related_2021-2024_v2.csv
    - Heat Related 2024 EOY Coroner-dataset.xlsx
    - Heat_Deaths_EOY_2025_v2.xlsx

    The loader keeps the latest file for each logical family and deduplicates
    final records by Case # across all selected files.
    """
    data_path = Path(data_dir)
    if not data_path.exists():
        return []

    groups: dict[str, list[Path]] = {
        "historical_csv": [],
        "eoy_2024": [],
        "eoy_2025": [],
        "other_heat": [],
    }

    for path in _candidate_files(data_path):
        name = _normalize_name(path)
        if path.suffix.lower() == ".csv" and "2021" in name and "2024" in name:
            groups["historical_csv"].append(path)
        elif "2024" in name and ("eoy" in name or "coroner" in name):
            groups["eoy_2024"].append(path)
        elif "2025" in name and ("eoy" in name or "deaths" in name or "coroner" in name):
            groups["eoy_2025"].append(path)
        else:
            groups["other_heat"].append(path)

    selected: list[Path] = []
    for paths in groups.values():
        if not paths:
            continue
        # Most recent modified file wins within a family. Ties are broken by name.
        selected.append(sorted(paths, key=lambda p: (p.stat().st_mtime, p.name))[-1])
    return selected


def _read_file(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path)
    elif path.suffix.lower() in {".xlsx", ".xls"}:
        df = pd.read_excel(path)
    else:
        raise ValueError(f"Unsupported data file type: {path}")
    df["_source_file"] = path.name
    df["_source_mtime"] = path.stat().st_mtime
    return df


def _extract_zip_from_text(value: object) -> str | None:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    match = re.search(r"\b(89\d{3})\b", str(value))
    return match.group(1) if match else None


def _clean_zip(value: object) -> str | None:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "missing", "unknown"}:
        return None
    # Excel often reads ZIPs as 89102.0.
    match = re.search(r"\b(\d{5})(?:\.0)?\b", text)
    if match:
        return match.group(1)
    return _extract_zip_from_text(text)


def _standardize_cases(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if DATE_COL not in df.columns:
        raise ValueError(f"Missing required column: {DATE_COL}")

    df["date"] = pd.to_datetime(df[DATE_COL], errors="coerce").dt.tz_localize(None)
    df = df.dropna(subset=["date"]).copy()

    if CASE_COL in df.columns:
        df[CASE_COL] = df[CASE_COL].astype(str).str.strip()
    else:
        # Last-resort stable-ish key for future files without case numbers.
        df[CASE_COL] = (
            df["date"].dt.strftime("%Y-%m-%d")
            + "|"
            + df.index.astype(str)
            + "|"
            + df["_source_file"].astype(str)
        )

    incident_zip = pd.Series([None] * len(df), index=df.index, dtype="object")
    for col in ["Incident Location Zip Code", "Incident Zip", "Zip Code"]:
        if col in df.columns:
            incident_zip = incident_zip.fillna(df[col].map(_clean_zip))

    # Some EOY XLSX files do not have explicit ZIP columns. Parse only ZIP-level
    # information from location text; exact addresses are never exposed.
    for col in ["Incident Location", "Death Location", "Death Location Zip Code"]:
        if col in df.columns:
            incident_zip = incident_zip.fillna(df[col].map(_clean_zip))

    df[ZIP_COL] = incident_zip

    if "Temperature" in df.columns:
        df["temperature"] = pd.to_numeric(df["Temperature"], errors="coerce")
    else:
        df["temperature"] = np.nan

    df["year"] = df["date"].dt.year
    df["month"] = df["date"].dt.month
    return df


def load_case_data(data_dir: str | Path = "data") -> pd.DataFrame:
    """Load, standardize, and deduplicate all heat-death case sources."""
    paths = find_latest_source_files(data_dir)
    if not paths:
        raise FileNotFoundError(
            f"No supported heat/coroner source files found in {Path(data_dir).resolve()}"
        )

    frames: list[pd.DataFrame] = []
    for path in paths:
        try:
            frames.append(_standardize_cases(_read_file(path)))
        except Exception as exc:
            raise RuntimeError(f"Failed loading {path.name}: {exc}") from exc

    cases = pd.concat(frames, ignore_index=True, sort=False)

    # Prefer the newest source and the most complete row when Case # overlaps.
    completeness = cases.notna().sum(axis=1)
    cases["_row_completeness"] = completeness
    cases = cases.sort_values(
        by=[CASE_COL, "_source_mtime", "_row_completeness"],
        ascending=[True, True, True],
    )
    cases = cases.drop_duplicates(subset=[CASE_COL], keep="last").copy()
    cases = cases.sort_values("date").reset_index(drop=True)
    return cases


def build_timeseries(cases: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Build daily, weekly, and monthly count time series with zero-filled gaps."""
    if cases.empty:
        empty = pd.DataFrame(columns=["date", "heat_death_count"])
        return empty, empty.rename(columns={"date": "week_ending"}), empty

    start = cases["date"].min().normalize()
    end = cases["date"].max().normalize()
    date_index = pd.date_range(start=start, end=end, freq="D")

    daily_counts = (
        cases.assign(date_only=cases["date"].dt.normalize())
        .groupby("date_only")
        .size()
        .reindex(date_index, fill_value=0)
        .rename("heat_death_count")
        .reset_index()
        .rename(columns={"index": "date"})
    )

    weekly = (
        daily_counts.set_index("date")["heat_death_count"]
        .resample("W-SUN")
        .sum()
        .rename("heat_death_count")
        .reset_index()
        .rename(columns={"date": "week_ending"})
    )

    monthly = (
        daily_counts.set_index("date")["heat_death_count"]
        .resample("MS")
        .sum()
        .rename("heat_death_count")
        .reset_index()
    )

    return daily_counts, weekly, monthly


def load_all(data_dir: str | Path = "data") -> LoadedData:
    cases = load_case_data(data_dir)
    daily, weekly, monthly = build_timeseries(cases)
    max_death_date = None if cases.empty else pd.to_datetime(cases["date"].max()).normalize()
    return LoadedData(
        cases=cases,
        daily=daily,
        weekly=weekly,
        monthly=monthly,
        max_death_date=max_death_date,
        total_cases=int(len(cases)),
        source_files=sorted(cases["_source_file"].dropna().unique().tolist()),
    )


def get_zip_counts(cases: pd.DataFrame) -> pd.DataFrame:
    """Return ZIP-level aggregate counts only, safe for public map rendering."""
    if cases.empty or ZIP_COL not in cases.columns:
        return pd.DataFrame(columns=["zip_code", "heat_death_count", "first_death_date", "last_death_date"])

    z = cases.dropna(subset=[ZIP_COL]).copy()
    if z.empty:
        return pd.DataFrame(columns=["zip_code", "heat_death_count", "first_death_date", "last_death_date"])

    z["zip_code"] = z[ZIP_COL].astype(str).str.extract(r"(\d{5})", expand=False)
    z = z.dropna(subset=["zip_code"])

    return (
        z.groupby("zip_code")
        .agg(
            heat_death_count=(CASE_COL, "count"),
            first_death_date=("date", "min"),
            last_death_date=("date", "max"),
        )
        .reset_index()
        .sort_values("heat_death_count", ascending=False)
    )


def load_monthly_timeseries_if_present(data_dir: str | Path = "data") -> pd.DataFrame | None:
    """Optional helper for diagnostics/backfills."""
    data_path = Path(data_dir)
    paths = list(data_path.glob("monthly_heat_death_timeseries*.csv"))
    if not paths:
        return None
    path = sorted(paths, key=lambda p: (p.stat().st_mtime, p.name))[-1]
    df = pd.read_csv(path)
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
    return df


def redact_case_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Remove PII/exact-location columns before any accidental API exposure."""
    pii_cols = [
        "Name",
        "Incident Location",
        "Death Location",
        "State of Residence",
        "How Injury Occurred",
    ]
    return df.drop(columns=[c for c in pii_cols if c in df.columns], errors="ignore")
