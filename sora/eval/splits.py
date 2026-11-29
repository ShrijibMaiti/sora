"""Time splits shared by every model (spec §34.6): never shuffled, counted back from the newest data, so each model
is judged on the most recent behaviour (CAMS's errors drift; e.g. its Delhi summer bias jumped in March 2025).

  test   the last TEST_DAYS        reported metrics and quality gates
  cal    the CAL_DAYS before       conformal ranges, error correlations, tuning of the live adjustments
  es     the ES_DAYS before        early stopping
  train  everything earlier
"""
import numpy as np
import pandas as pd

TEST_DAYS, CAL_DAYS, ES_DAYS = 91, 122, 91


def splits_for(df: pd.DataFrame) -> dict:
    """{name: (from, to)} as ISO dates, counted back from the newest row of a table with a `time` column."""
    end = df.time.max().normalize() + pd.Timedelta(days=1)
    t = end - pd.Timedelta(days=TEST_DAYS)
    c = t - pd.Timedelta(days=CAL_DAYS)
    e = c - pd.Timedelta(days=ES_DAYS)
    d = lambda x: f"{x:%Y-%m-%d}"
    return {"train": (None, d(e)), "es": (d(e), d(c)), "cal": (d(c), d(t)), "test": (d(t), None)}


def in_split(times, name: str, splits: dict) -> np.ndarray:
    """Boolean mask over UTC timestamps for one split."""
    t = pd.DatetimeIndex(pd.to_datetime(times, utc=True))
    lo, hi = splits[name]
    m = np.ones(len(t), bool)
    if lo:
        m &= t >= pd.Timestamp(lo, tz="UTC")
    if hi:
        m &= t < pd.Timestamp(hi, tz="UTC")
    return m


def part(df: pd.DataFrame, name: str, splits: dict) -> np.ndarray:
    """Rows of `df` in one split."""
    return in_split(df.time, name, splits)
