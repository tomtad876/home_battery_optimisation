"""Demand profile: holiday-day exclusion, recency weighting, upper-tail reserve.

Regression (2026-12-23): a flat trailing 7-day mean of `loadsPower` treated an
intermittent winter heat pump as ~0.1 kWh/slot and left the 5 kWh battery pinned
at the 20% floor through the 41.58p Cosy peak, importing 0.5-2.5 kWh/slot.
Holiday-mode days made it worse for a week after returning.
"""
import os
from unittest.mock import patch

import pandas as pd
import pytest

from app.services import data_provider


def test_profile_constants_are_configured():
    assert data_provider.DEMAND_LOOKBACK_DAYS >= 14
    assert 0 < data_provider.DEMAND_RECENCY_HALF_LIFE_DAYS <= 7


def test_sql_excludes_holiday_days_and_uses_upper_tail():
    """Inspect the generated SQL for the two guards that fix the regression."""
    captured = {}

    class _Result:
        def mappings(self):
            return self

        def all(self):
            return []

    class _Session:
        def execute(self, sql, params=None):
            captured["sql"] = str(sql)
            captured["params"] = params
            return _Result()

        def close(self):
            pass

    with patch.object(data_provider, "SessionLocal", return_value=_Session()):
        data_provider.get_optimiser_inputs("site-1")

    sql = captured["sql"]
    assert "holiday_days" in sql
    assert "NOT EXISTS" in sql
    assert "day_local" in sql
    assert "slot_upper" in sql
    assert "percentile_cont(0.90)" in sql
    assert "GREATEST" in sql
    assert "power(2.0" in sql
    assert captured["params"]["lookback_days"] == data_provider.DEMAND_LOOKBACK_DAYS
    assert captured["params"]["half_life_days"] == data_provider.DEMAND_RECENCY_HALF_LIFE_DAYS


def test_default_baseline_is_upper_tail():
    """Default mode must plan for the upper tail, not the mean."""
    periods = pd.date_range("2026-12-23T08:00", periods=4, freq="30min", tz="UTC")
    rows = []
    for _ in range(4):
        rows.append({
            "period_end": periods[len(rows) % len(periods)],
            "pv_estimate": 0.0,
            "agile_import_price": 30.0,
            "agile_export_price": 15.0,
            "avg_import_price": 30.0,
            "avg_export_price": 15.0,
            "demand_avg": 0.1,
            "demand_upper": 0.9,
            "demand_median": 0.05,
            "demand_base": 0.03,
        })

    class _Result:
        def mappings(self):
            return self

        def all(self):
            # unique timestamps only
            return [rows[i] for i in range(4)]

    class _Session:
        def execute(self, sql, params=None):
            return _Result()

        def close(self):
            pass

    with patch.object(data_provider, "SessionLocal", return_value=_Session()), \
         patch.object(data_provider, "_holiday_active", return_value=False), \
         patch.object(data_provider, "get_active_tariff", return_value=None), \
         patch.object(data_provider, "resolve_prices", return_value=(
             pd.Series([13.59] * 4), pd.Series([15.0] * 4), pd.Series([False] * 4)
         )), \
         patch.object(data_provider, "_add_planned_events"), \
         patch.dict(os.environ, {"DEMAND_BASELINE": "upper"}):
        df = data_provider.get_optimiser_inputs("site-1")

    assert df["demand"].tolist() == pytest.approx([0.9] * 4)


def test_mean_and_median_overrides_still_work():
    """A/B overrides via DEMAND_BASELINE must be preserved."""
    periods = pd.date_range("2026-12-23T08:00", periods=2, freq="30min", tz="UTC")
    rows = [
        {"period_end": periods[0], "pv_estimate": 0.0, "agile_import_price": 30.0,
         "agile_export_price": 15.0, "avg_import_price": 30.0, "avg_export_price": 15.0,
         "demand_avg": 0.2, "demand_upper": 0.9, "demand_median": 0.1, "demand_base": 0.03},
        {"period_end": periods[1], "pv_estimate": 0.0, "agile_import_price": 30.0,
         "agile_export_price": 15.0, "avg_import_price": 30.0, "avg_export_price": 15.0,
         "demand_avg": 0.2, "demand_upper": 0.9, "demand_median": 0.1, "demand_base": 0.03},
    ]

    class _Result:
        def mappings(self):
            return self

        def all(self):
            return rows

    class _Session:
        def execute(self, sql, params=None):
            return _Result()

        def close(self):
            pass

    for mode, expected in (("mean", 0.2), ("median", 0.1)):
        with patch.object(data_provider, "SessionLocal", return_value=_Session()), \
             patch.object(data_provider, "_holiday_active", return_value=False), \
             patch.object(data_provider, "get_active_tariff", return_value=None), \
             patch.object(data_provider, "resolve_prices", return_value=(
                 pd.Series([13.59] * 2), pd.Series([15.0] * 2), pd.Series([False] * 2)
             )), \
             patch.object(data_provider, "_add_planned_events"), \
             patch.dict(os.environ, {"DEMAND_BASELINE": mode}):
            df = data_provider.get_optimiser_inputs("site-1")
        assert df["demand"].tolist() == pytest.approx([expected] * 2)
