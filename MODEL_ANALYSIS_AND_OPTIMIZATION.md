# Model Analysis and Optimization Notes

## Current model weaknesses

### Weekly counts and sparse off-season observations

Weekly count modelling is reasonable for operational forecasting, but heat deaths are highly seasonal. Many October-through-March weeks contain zeros or near-zeros, while June-through-August weeks can spike sharply. A standard Poisson model assumes equal mean and variance, so it can understate uncertainty during peak season and overfit the long off-season zero pattern. Negative Binomial improves overdispersion handling, but it still may not fully capture structural zeros. That is why this implementation compares Poisson, Negative Binomial, and Zero-Inflated Negative Binomial.

### Recursive forecast uncertainty

A recursive loop can compound error because each predicted week becomes an input to the next week. This implementation keeps the horizon short, exposes prediction intervals, and uses a fallback bridge when the most recent complete observed week is more than seven days behind the present day. Instead of recursively stepping through every missing week, it interpolates from the last observed count to the model's next-full-week prediction.

### Partial-year 2025 data

Partial-year records should not be treated as complete annual seasonality. The pipeline trains on complete historical weeks only and uses date-derived seasonality features instead of annual totals. Data staleness is explicitly reported. If the max `Date of Death` is more than 21 days behind the present day, the dashboard shows a warning.

### Temperature covariate

The original notebook had a `Temperature` field in the 2021–2024 case-level CSV but did not use temperature as a model covariate. This implementation tries to fetch daily max temperature for Las Vegas from Open-Meteo and aggregates it to weekly max temperature. If the weather API is unavailable, it falls back to the source temperature field and then week-of-year climatology. This improves forecast sensitivity to actual heat conditions instead of relying only on calendar seasonality.

### Runtime geocoding reliability

Runtime Nominatim geocoding can introduce latency, rate-limit risk, and availability risk. The production version uses a persistent `cache/heat_zip_geocode_cache.csv` volume plus built-in approximate ZIP fallback centroids for common Clark County ZIPs. New ZIPs are geocoded only once and then cached across container restarts.

## Implemented improvements

### Feature engineering

Implemented in `app/forecast.py`:

- `week_of_year` cyclic encoding using sine/cosine.
- `year_trend` term for secular increases over time.
- `temp_max` weekly max temperature covariate from Open-Meteo or fallback sources.
- `is_peak_season` binary flag for June through September.
- `lag1_log` term to support short recursive week-to-week forecasting.

### Model selection

Implemented model comparison between:

- Poisson
- Negative Binomial
- Zero-Inflated Negative Binomial

The selection process computes:

- AIC
- BIC
- Time-series cross-validated MAE

The selected model prioritizes out-of-sample MAE, then AIC, then BIC.

### Uncertainty quantification

The forecast output includes 80% and 95% prediction intervals for each prorated forecast week and for the total 14-day prediction. Intervals use model-specific count simulation: Poisson for Poisson fits and Negative Binomial simulation using the fitted dispersion parameter for NegBin/ZINB.

### Forecast bridging

When source data is stale enough that the last complete historical week ended more than seven days before the present day, the pipeline does not recursively step through every missing week. It directly interpolates from the last observed weekly count toward the model's next-full-week prediction using elapsed days as the weight.

### Data freshness

At startup and every refresh, the pipeline compares the max `Date of Death` to the present day. If staleness exceeds 21 days, the JSON output includes `data_freshness_warning`, and the dashboard displays a prominent banner.

### Production output contract

Every successful run writes `output/forecast_output.json` with:

- UTC generation timestamp
- present day
- forecast window
- data last-updated date
- staleness days
- selected model
- AIC and CV MAE
- weekly forecasts with 80%/95% intervals
- total 14-day forecast with 80%/95% intervals

If the model fails, the API still returns valid JSON with `status: "error"` and a plain-English message.
