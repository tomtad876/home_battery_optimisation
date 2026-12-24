"""Tests for the battery optimiser (LP solver)."""
import pytest
import pandas as pd
import numpy as np
from app.core.optimiser import (
    mvp_cost_minimiser,
    DEFAULT_CHARGE_EFFICIENCY,
    DEFAULT_DISCHARGE_EFFICIENCY,
)


class TestOptimiser:
    """Test suite for LP battery optimiser."""

    def _build_inputs(self, solar_df, prices_df, demand_profile):
        """Merge fixtures into a single optimiser-ready DataFrame."""
        inputs = solar_df.merge(prices_df, on="period_end", how="left")
        demand_map = demand_profile.set_index("time_of_day")["energy_kwh"].to_dict()
        inputs["demand"] = inputs["period_end"].dt.time.map(lambda t: demand_map.get(t, 0.5))
        return inputs

    def test_optimiser_returns_dataframe(self, sample_solar_df, sample_prices_df, sample_demand_profile, optimiser_params):
        """Test that optimiser returns a DataFrame with expected columns."""
        inputs = self._build_inputs(sample_solar_df, sample_prices_df, sample_demand_profile)
        result = mvp_cost_minimiser(inputs_df=inputs, **optimiser_params)
        assert isinstance(result, pd.DataFrame)
        expected_cols = [
            "period_end", "demand", "pv_estimate", "price",
            "batt_charge_kwh", "batt_discharge_kwh",
            "grid_import_kwh", "grid_export_kwh",
            "soc_kwh", "soc_pct", "net_battery_kwh", "cost_gbp"
        ]
        for col in expected_cols:
            assert col in result.columns, f"Missing column: {col}"

    def test_optimiser_respects_soc_bounds(self, sample_solar_df, sample_prices_df, sample_demand_profile, optimiser_params):
        """Test that SOC stays within min/max bounds."""
        inputs = self._build_inputs(sample_solar_df, sample_prices_df, sample_demand_profile)
        result = mvp_cost_minimiser(inputs_df=inputs, **optimiser_params)
        min_soc_kwh = optimiser_params["min_soc_pct"] / 100 * optimiser_params["battery_capacity_kwh"]
        max_soc_kwh = optimiser_params["max_soc_pct"] / 100 * optimiser_params["battery_capacity_kwh"]

        assert (result["soc_kwh"] >= min_soc_kwh - 1e-6).all(), "SOC below minimum"
        assert (result["soc_kwh"] <= max_soc_kwh + 1e-6).all(), "SOC above maximum"

    def test_optimiser_energy_balance(self, sample_solar_df, sample_prices_df, sample_demand_profile, optimiser_params):
        """Test energy balance: solar + discharge + import = demand + charge + export + spill."""
        inputs = self._build_inputs(sample_solar_df, sample_prices_df, sample_demand_profile)
        result = mvp_cost_minimiser(inputs_df=inputs, **optimiser_params)
        lhs = result["pv_estimate"] + result["batt_discharge_kwh"] + result["grid_import_kwh"] - result["solar_spill_kwh"]
        rhs = result["demand"] + result["batt_charge_kwh"] + result["grid_export_kwh"]

        # Allow small numerical tolerance
        np.testing.assert_allclose(lhs, rhs, rtol=1e-5, atol=1e-6)

    def test_optimiser_2kw_charge_limit_caps_slot_energy(self):
        """At 2 kW a half-hour slot can absorb at most 1 kWh AC (0.95 stored)."""
        periods = pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC")
        inputs = pd.DataFrame({
            "period_end": periods,
            "pv_estimate": [0.0, 0.0],
            "price": [5.0, 50.0],
            "export_price": [0.0, 0.0],
            "demand": [0.0, 1.0],
        })
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=5.0,
            initial_soc_pct=20.0,
            min_soc_pct=20.0,
            max_soc_pct=100.0,
            charge_power_kw=2.0,
            discharge_power_kw=3.0,
        )
        assert result["batt_charge_kwh"].max() == pytest.approx(1.0, abs=1e-3)
        assert (result["batt_charge_kwh"] <= 1.0 + 1e-6).all()

    def test_optimiser_respects_power_limits(self, sample_solar_df, sample_prices_df, sample_demand_profile, optimiser_params):
        """Test that charge/discharge power limits are respected."""
        inputs = self._build_inputs(sample_solar_df, sample_prices_df, sample_demand_profile)
        result = mvp_cost_minimiser(inputs_df=inputs, **optimiser_params)
        dt = 0.5  # half-hour
        max_charge_energy = optimiser_params["charge_power_kw"] * dt
        max_discharge_energy = optimiser_params["discharge_power_kw"] * dt

        assert (result["batt_charge_kwh"] <= max_charge_energy + 1e-6).all()
        assert (result["batt_discharge_kwh"] <= max_discharge_energy + 1e-6).all()

    def test_optimiser_soc_continuity(self, sample_solar_df, sample_prices_df, sample_demand_profile, optimiser_params):
        """SOC follows the efficiency-aware balance: SOC[t] = SOC[t-1] + eta_c*charge - discharge/eta_d."""
        inputs = self._build_inputs(sample_solar_df, sample_prices_df, sample_demand_profile)
        result = mvp_cost_minimiser(inputs_df=inputs, **optimiser_params)
        init_soc_kwh = optimiser_params["initial_soc_pct"] / 100 * optimiser_params["battery_capacity_kwh"]

        # Check first period
        expected_soc_0 = (
            init_soc_kwh
            + DEFAULT_CHARGE_EFFICIENCY * result.iloc[0]["batt_charge_kwh"]
            - result.iloc[0]["batt_discharge_kwh"] / DEFAULT_DISCHARGE_EFFICIENCY
        )
        np.testing.assert_allclose(result.iloc[0]["soc_kwh"], expected_soc_0, rtol=1e-5)

        # Check subsequent periods
        for t in range(1, len(result)):
            expected_soc_t = (
                result.iloc[t-1]["soc_kwh"]
                + DEFAULT_CHARGE_EFFICIENCY * result.iloc[t]["batt_charge_kwh"]
                - result.iloc[t]["batt_discharge_kwh"] / DEFAULT_DISCHARGE_EFFICIENCY
            )
            np.testing.assert_allclose(result.iloc[t]["soc_kwh"], expected_soc_t, rtol=1e-5)

    def test_optimiser_charges_at_low_price(self, optimiser_params):
        """Test that optimiser tends to charge during low-price periods."""
        # 4-period scenario: cheap import first, expensive later, zero solar
        # With initial SOC at minimum, optimiser must import to meet demand
        solar = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=4, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0, 0.0, 0.0]
        })
        prices = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=4, freq="30min", tz="UTC"),
            "price": [5.0, 5.0, 50.0, 50.0],
            "export_price": [2.0, 2.0, 25.0, 25.0],
        })
        demand_profile = pd.DataFrame({
            "time_of_day": [pd.Timestamp("2025-09-20 00:00").time()] * 4,
            "energy_kwh": [0.5, 0.5, 0.5, 0.5]
        })

        inputs = solar.merge(prices, on="period_end", how="left")
        demand_map = demand_profile.set_index("time_of_day")["energy_kwh"].to_dict()
        inputs["demand"] = inputs["period_end"].dt.time.map(lambda t: demand_map.get(t, 0.5))
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=15.0,
            initial_soc_pct=20.0,  # Start at minimum SOC
            min_soc_pct=20.0,
            max_soc_pct=90.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
        )
        # With SOC at minimum, battery can't discharge to meet demand,
        # so it must import. Total import across 4 periods should be
        # higher in cheap periods (0-1) than expensive periods (2-3).
        import_cheap = result.iloc[:2]["grid_import_kwh"].sum()
        import_expensive = result.iloc[2:]["grid_import_kwh"].sum()
        assert import_cheap >= import_expensive, (
            f"Should import more in cheap periods: cheap={import_cheap:.2f}, expensive={import_expensive:.2f}"
        )

    def test_optimiser_initial_soc_set_correctly(self, sample_solar_df, sample_prices_df, sample_demand_profile):
        """Test that initial SOC is set from parameter."""
        inputs = sample_solar_df.merge(sample_prices_df, on="period_end", how="left")
        demand_map = sample_demand_profile.set_index("time_of_day")["energy_kwh"].to_dict()
        inputs["demand"] = inputs["period_end"].dt.time.map(lambda t: demand_map.get(t, 0.5))
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=10.0,
            initial_soc_pct=60.0,
            min_soc_pct=20.0,
            max_soc_pct=90.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
        )
        # First SOC should be approximately 60% of 10 kWh
        expected_first_soc = 0.60 * 10.0
        # Account for first period's (efficiency-aware) charge/discharge
        first_net = (
            DEFAULT_CHARGE_EFFICIENCY * result.iloc[0]["batt_charge_kwh"]
            - result.iloc[0]["batt_discharge_kwh"] / DEFAULT_DISCHARGE_EFFICIENCY
        )
        expected_soc_after_first = expected_first_soc + first_net
        np.testing.assert_allclose(result.iloc[0]["soc_kwh"], expected_soc_after_first, rtol=1e-5)

    def _constant_price_inputs(self, n=12, price=20.0, export_price=8.0):
        """Flat-price, no-solar, no-demand inputs — isolates terminal behaviour."""
        periods = pd.date_range("2025-09-20", periods=n, freq="30min", tz="UTC")
        return pd.DataFrame({
            "period_end": periods,
            "pv_estimate": [0.0] * n,
            "price": [price] * n,
            "export_price": [export_price] * n,
            "demand": [0.0] * n,
        })

    def _flat_params(self):
        return dict(
            battery_capacity_kwh=5.0,
            initial_soc_pct=50.0,
            min_soc_pct=20.0,
            max_soc_pct=90.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
        )

    def test_salvage_value_prevents_terminal_dump(self):
        """A salvage value above the export price stops the end-of-horizon dump."""
        inputs = self._constant_price_inputs()

        # No salvage: positive export price and no future obligation → dump to min SOC.
        dumped = mvp_cost_minimiser(inputs_df=inputs, **self._flat_params(), salvage_value_pence=0.0)
        assert dumped["soc_pct"].iloc[-1] < 25.0, (
            f"Without salvage the battery should dump to ~min SOC, got {dumped['soc_pct'].iloc[-1]:.1f}%"
        )

        # Salvage above export price (40p vs 8p export): holding charge is worth
        # more than exporting it, so the battery should stay near its initial SOC.
        held = mvp_cost_minimiser(inputs_df=inputs, **self._flat_params(), salvage_value_pence=40.0)
        assert held["soc_pct"].iloc[-1] > 45.0, (
            f"With salvage above export the battery should hold charge, got {held['soc_pct'].iloc[-1]:.1f}%"
        )

    def test_resolve_salvage_prefers_an_explicit_value(self):
        """Callers persist the value they resolved; it must match what the LP uses."""
        from app.core.optimiser import resolve_salvage_value_pence
        inputs = pd.DataFrame({"price": [25.0] * 4 + [50.0] * 1})

        assert resolve_salvage_value_pence(inputs, 42.0) == 42.0

    def test_resolve_salvage_defaults_to_the_lp_default(self):
        """Without an explicit value, the resolver must return the LP's own default."""
        from app.core.optimiser import resolve_salvage_value_pence, _default_salvage_value_pence
        inputs = pd.DataFrame({"price": [25.0, 30.0, 40.0], "is_synthetic": [False, False, True]})

        # Mean of the real slots only (25, 30) => 27.5, exactly as the LP would.
        assert resolve_salvage_value_pence(inputs) == pytest.approx(27.5)
        assert resolve_salvage_value_pence(inputs) == _default_salvage_value_pence(inputs)

    def test_default_salvage_excludes_synthetic_prices(self):
        """Default salvage = mean of real prices; synthetic tail must not inflate it."""
        from app.core.optimiser import _default_salvage_value_pence
        inputs = self._constant_price_inputs(n=8, price=20.0)
        # Mark the last 4 periods as synthetic (backfilled) at 200p/kWh.
        inputs["is_synthetic"] = [False] * 4 + [True] * 4
        inputs.loc[inputs["is_synthetic"], "price"] = 200.0
        assert _default_salvage_value_pence(inputs) == 20.0

        # Without the flag column, the default is the mean of all prices.
        plain = inputs.drop(columns=["is_synthetic"])
        assert _default_salvage_value_pence(plain) == 110.0  # (4*20 + 4*200)/8

    def test_is_synthetic_propagates_to_result(self):
        """The synthetic flag is carried through to the optimiser output."""
        inputs = self._constant_price_inputs(n=4)
        inputs["is_synthetic"] = [False, False, True, True]
        result = mvp_cost_minimiser(inputs_df=inputs, **self._flat_params())
        assert "is_synthetic" in result.columns
        assert list(result["is_synthetic"]) == [False, False, True, True]


class TestRoundTripEfficiency:
    """§4a — the LP must only cycle when the spread beats the round-trip losses."""

    def _cycle_inputs(self, export_pence):
        """Two periods: sell into period 0, buy back in period 1.

        min == initial == max SOC so the battery can only cycle (never
        stockpile), and the terminal salvage equals the export price so an
        unreplaced dump is cost-neutral. That isolates the arbitrage decision.
        """
        return pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0],
            "price": [100.0, 27.9],          # import: expensive then 27.9p
            "export_price": [export_pence, 1.0],
            "demand": [0.0, 0.0],
        })

    def _cycle_params(self, **overrides):
        params = dict(
            battery_capacity_kwh=10.0,
            initial_soc_pct=50.0,
            min_soc_pct=20.0,
            max_soc_pct=50.0,   # can't stockpile above the start
            charge_power_kw=10.0,
            discharge_power_kw=10.0,
            salvage_value_pence=29.0,
            # Isolate the efficiency mechanism; battery wear is priced (and
            # tested) separately in TestThroughputCost.
            throughput_cost_pence_per_kwh=0.0,
        )
        params.update(overrides)
        return params

    def test_lossless_would_cycle_on_a_thin_spread(self):
        """Baseline: with no losses the 27.9 -> 29p spread is (barely) worth it."""
        result = mvp_cost_minimiser(
            inputs_df=self._cycle_inputs(29.0),
            **self._cycle_params(charge_efficiency=1.0, discharge_efficiency=1.0),
        )
        assert result["batt_discharge_kwh"].sum() > 1.0, "lossless LP should cycle"

    def test_efficiency_blocks_the_marginal_cycle(self):
        """Tom's case: exporting at 29p to buy back at 27.9p is not worth ~0.90 round-trip."""
        result = mvp_cost_minimiser(
            inputs_df=self._cycle_inputs(29.0), **self._cycle_params()
        )
        assert result["batt_discharge_kwh"].sum() < 0.2, (
            f"efficient LP should not cycle for a 1.1p spread, discharged "
            f"{result['batt_discharge_kwh'].sum():.3f} kWh"
        )

    def test_efficiency_allows_a_wide_spread(self):
        """A spread that clears buy/(eta_c*eta_d) (~30.9p) should still cycle."""
        result = mvp_cost_minimiser(
            inputs_df=self._cycle_inputs(35.0), **self._cycle_params()
        )
        assert result["batt_discharge_kwh"].sum() > 1.0, "wide spread should still arbitrage"

    def test_efficiency_below_one_drains_more_soc_to_export(self):
        """To deliver 1 kWh AC the battery must give up 1/eta_d stored kWh."""
        result = mvp_cost_minimiser(
            inputs_df=self._cycle_inputs(35.0), **self._cycle_params()
        )
        discharge = result["batt_discharge_kwh"].iloc[0]
        soc_drop = self._cycle_params()["initial_soc_pct"] / 100 * 10.0 - result["soc_kwh"].iloc[0]
        np.testing.assert_allclose(
            soc_drop, discharge / DEFAULT_DISCHARGE_EFFICIENCY, rtol=1e-4
        )


class TestGridLimits:
    """§4c — grid import/export decoupled from battery power, plus solar spill."""

    def test_demand_spike_above_battery_power_is_feasible(self):
        """Kettle + oven (4 kWh in a half hour) at min SOC must not make the LP infeasible."""
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0],
            "price": [20.0, 20.0],
            "export_price": [5.0, 5.0],
            "demand": [4.0, 0.5],
        })
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=10.0,
            initial_soc_pct=20.0,
            min_soc_pct=20.0,
            max_soc_pct=100.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
        )
        # Battery can't help (at min SOC), so the grid must cover the spike.
        assert result["grid_import_kwh"].iloc[0] >= 3.9

    def test_grid_limit_binds_and_solar_spills(self):
        """Full battery + huge solar: export is capped at the grid limit, the rest spills."""
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [10.0, 0.0],   # 20 kW for a half hour
            "price": [20.0, 20.0],
            "export_price": [5.0, 5.0],
            "demand": [0.5, 0.5],
        })
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=10.0,
            initial_soc_pct=100.0,
            min_soc_pct=20.0,
            max_soc_pct=100.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
            grid_limit_kw=5.0,   # export capped at 2.5 kWh per half hour
        )
        assert result["grid_export_kwh"].iloc[0] <= 2.5 + 1e-6
        assert result["solar_spill_kwh"].iloc[0] > 6.0


class TestRobustness:
    """§4e / §4g — below-min start recovery and input validation."""

    def test_initial_soc_below_min_recovers_without_error(self):
        """Starting below min SOC used to be infeasible at t=0."""
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=4, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0, 0.0, 0.0],
            "price": [20.0, 20.0, 20.0, 20.0],
            "export_price": [5.0, 5.0, 5.0, 5.0],
            "demand": [0.5, 0.5, 0.5, 0.5],
        })
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=10.0,
            initial_soc_pct=10.0,   # below min
            min_soc_pct=20.0,
            max_soc_pct=100.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
        )
        # No discharge below the start while recovering, and it climbs.
        assert (result["batt_discharge_kwh"] < 1e-6).all()
        assert result["soc_kwh"].iloc[-1] > 1.0

    def test_zero_capacity_raises(self):
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0],
            "price": [20.0, 20.0],
            "export_price": [5.0, 5.0],
            "demand": [0.5, 0.5],
        })
        with pytest.raises(ValueError, match="battery_capacity_kwh"):
            mvp_cost_minimiser(inputs_df=inputs, battery_capacity_kwh=0.0)

    def test_invalid_efficiency_raises(self):
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0],
            "price": [20.0, 20.0],
            "export_price": [5.0, 5.0],
            "demand": [0.5, 0.5],
        })
        with pytest.raises(ValueError, match="efficiency"):
            mvp_cost_minimiser(inputs_df=inputs, charge_efficiency=1.5)


class TestNetGridFlows:
    """Regression: the LP used to trade with itself across the meter.

    Import and export were priced independently, so whenever the export price
    beat the import price — which is what Agile looks like at low and negative
    prices — the optimiser imported 7.5 kWh and exported 7.5 kWh in the *same*
    half-hour and booked the spread as profit. On a real 96-slot plan (run
    `ab9b5ed3`, 2026-10-24) that was 294 kWh of phantom flow and ~£12 of
    phantom revenue, and because the phantom trade out-earned every battery
    action the plan sat on the 20% SOC floor right through a −7.5p window
    instead of filling up.

    A meter settles net: one direction per half-hour. That needs a binary in the
    slots where the spread inverts, so those solves are small MILPs (HiGHS).

    NB: `grid_import_kwh`/`grid_export_kwh` in the result are *netted* for
    display, and netting preserves (import − export), so the energy-balance
    assertions in this file cannot see simultaneous gross flows.
    `test_reported_cost_matches_a_net_settled_meter` is the pin for the phantom
    trade — don't simplify it away.
    """

    def _inputs(self, prices, export_prices, demand=0.15, solar=None, start="2026-10-25 00:00"):
        n = len(prices)
        if solar is None:
            solar = [0.0] * n
        if not isinstance(demand, (list, tuple)):
            demand = [demand] * n
        return pd.DataFrame({
            "period_end": pd.date_range(start, periods=n, freq="30min", tz="UTC"),
            "price": prices,
            "export_price": export_prices,
            "demand": demand,
            "pv_estimate": solar,
        })

    def _params(self, **overrides):
        params = dict(
            battery_capacity_kwh=5.0,
            initial_soc_pct=21.0,
            min_soc_pct=20.0,
            max_soc_pct=100.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
        )
        params.update(overrides)
        return params

    def _physical_cost(self, result):
        """What the same flows would actually cost at a net-settled meter."""
        net = result["grid_import_kwh"] - result["grid_export_kwh"]
        return np.where(
            net > 0,
            net * result["price"] / 100.0,
            net * result["export_price_pence"] / 100.0,
        ).sum()

    def test_reported_cost_matches_a_net_settled_meter(self):
        """The headline cost must be the cost of the net flows, not gross trades."""
        # The shape of the failed 2026-10-24 plan: export above import
        # throughout, with a deeply negative block where the phantom trade paid
        # best. Before the fix the live plan reported -£12.77 where its net
        # flows actually cost -£0.69.
        inputs = self._inputs(
            prices=[6.29, 2.01, 0.48, -0.94, -7.54, -6.28, -4.14, 30.0, 32.0, 31.0],
            export_prices=[5.08, 3.17, 1.11, 1.36, 1.60, 1.60, 1.51, 15.0, 16.0, 15.5],
        )
        result = mvp_cost_minimiser(inputs_df=inputs, salvage_value_pence=10.0, **self._params())

        assert result["cost_gbp"].sum() == pytest.approx(self._physical_cost(result), abs=1e-6)

    def test_no_flows_at_all_when_there_is_nothing_to_trade(self):
        """Flat 0.48p import / 1.11p export, no load, no solar, frozen battery.

        Before the fix this "earned" (1.11 - 0.48) x 7.5p per half-hour from
        importing and exporting the same energy. The battery is pinned so the
        only trade available is the phantom one.
        """
        inputs = self._inputs(prices=[0.48] * 6, export_prices=[1.11] * 6, demand=0.0)
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            salvage_value_pence=10.0,
            **self._params(initial_soc_pct=20.0, min_soc_pct=20.0, max_soc_pct=20.0),
        )

        assert result["grid_import_kwh"].abs().max() < 1e-6
        assert result["grid_export_kwh"].abs().max() < 1e-6
        assert result["cost_gbp"].sum() == pytest.approx(0.0, abs=1e-6)

    def test_battery_buys_in_the_negative_block(self):
        """The actual complaint: it should charge when it is paid to import."""
        inputs = self._inputs(
            prices=[6.0, 2.0, 0.5, -1.0, -3.0, -7.5, -6.0, -2.0, 30.0, 32.0],
            export_prices=[3.0, 1.2, 1.1, 1.3, 1.4, 1.5, 1.5, 1.5, 15.0, 16.0],
        )
        result = mvp_cost_minimiser(inputs_df=inputs, salvage_value_pence=20.0, **self._params())

        negative = result["price"] < 0
        charged = result["batt_charge_kwh"].sum()
        assert charged > 1.0, f"expected a real charge, got {charged:.2f} kWh"
        assert result.loc[negative, "batt_charge_kwh"].sum() >= 0.9 * charged, (
            "the battery should do its buying inside the negative-price block, "
            f"got {result.loc[negative, 'batt_charge_kwh'].sum():.2f} of {charged:.2f} kWh"
        )

        # And the energy must still be there for the evening, not sold off cheap.
        assert result["soc_kwh"].iloc[-1] > result["soc_kwh"].iloc[0] - 1e-6

    def test_solar_spill_never_exceeds_available_solar(self):
        """Spill is curtailment, not a free sink for imported energy."""
        inputs = self._inputs(
            prices=[-5.0] * 6,
            export_prices=[1.0] * 6,
            demand=0.2,
            solar=[0.0, 0.0, 2.0, 2.0, 2.0, 0.0],
        )
        result = mvp_cost_minimiser(
            inputs_df=inputs,
            salvage_value_pence=10.0,
            grid_limit_kw=1.0,      # export capped at 0.5 kWh per half hour
            **self._params(initial_soc_pct=100.0),
        )

        assert (result["solar_spill_kwh"] >= -1e-9).all()
        assert (result["solar_spill_kwh"] <= result["pv_estimate"] + 1e-6).all()
        # With export capped and the battery full, some solar really must spill.
        assert result["solar_spill_kwh"].sum() > 1.0

    def test_energy_balance_holds_through_the_inverted_spread(self):
        """The new spray of constraints must not break the physical balance."""
        inputs = self._inputs(
            prices=[0.5, -1.0, -7.5, 4.0, 30.0, 31.0],
            export_prices=[1.1, 1.4, 1.6, 1.6, 15.0, 16.0],
            demand=[0.2, 0.1, 0.1, 0.4, 0.5, 0.5],
            solar=[0.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        )
        result = mvp_cost_minimiser(inputs_df=inputs, salvage_value_pence=15.0, **self._params())

        lhs = (
            result["pv_estimate"]
            + result["batt_discharge_kwh"]
            + result["grid_import_kwh"]
            - result["solar_spill_kwh"]
        )
        rhs = result["demand"] + result["batt_charge_kwh"] + result["grid_export_kwh"]
        np.testing.assert_allclose(lhs, rhs, rtol=1e-5, atol=1e-6)
        assert (result["soc_kwh"] >= 1.0 - 1e-6).all()   # 20% of 5 kWh
        assert (result["soc_kwh"] <= 5.0 + 1e-6).all()


class TestThroughputCost:
    """Battery wear is a cost: the LP must stop cycling for sub-penny edges.

    Added after the 2026-10-24 meter-netting fix exposed the real arbitrage
    underneath it: inside a long negative-price block the LP buys at -7.5p and
    exports at +1.5p over and over — six cycles of a 5 kWh battery in 48h for
    about £1 of cash. At ~£450/kWh installed over a 6,000-cycle life a full
    cycle costs ~37p, so those cycles were destroying more value than they
    made. Throughput is now priced at DEFAULT_THROUGHPUT_COST_PENCE_PER_KWH.
    """

    def _cycle_inputs(self, export_pence):
        """Sell 1 kWh into period 0, buy it back at 27.9p in period 1."""
        return pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0],
            "price": [100.0, 27.9],
            "export_price": [export_pence, 1.0],
            "demand": [0.0, 0.0],
        })

    def _params(self, **overrides):
        params = dict(
            battery_capacity_kwh=10.0,
            initial_soc_pct=50.0,
            min_soc_pct=20.0,
            max_soc_pct=50.0,   # can't stockpile above the start
            charge_power_kw=10.0,
            discharge_power_kw=10.0,
            salvage_value_pence=29.0,
        )
        params.update(overrides)
        return params

    def test_a_thin_spread_clears_efficiency_but_not_wear(self):
        """33p vs 27.9p covers the round-trip loss (~30.9p) but only just.

        Without a wear price the cycle is worth ~2p; with wear at 4p/kWh it
        costs ~8.4p of battery life for 1 kWh exported, so it must not happen.
        """
        lossless = mvp_cost_minimiser(
            inputs_df=self._cycle_inputs(33.0),
            **self._params(throughput_cost_pence_per_kwh=0.0),
        )
        assert lossless["batt_discharge_kwh"].sum() > 0.5, "sanity: this spread does clear efficiency"

        priced = mvp_cost_minimiser(inputs_df=self._cycle_inputs(33.0), **self._params())
        assert priced["batt_discharge_kwh"].sum() < 1e-6, (
            "a 2p edge must not buy 8p of battery wear, discharged "
            f"{priced['batt_discharge_kwh'].sum():.2f} kWh"
        )

    def test_a_wide_spread_still_cycles(self):
        """60p vs 27.9p clears both the losses (~30.9p) and the wear (~8.4p)."""
        result = mvp_cost_minimiser(inputs_df=self._cycle_inputs(60.0), **self._params())
        assert result["batt_discharge_kwh"].sum() > 0.5

    def test_reported_cost_stays_cash_not_wear(self):
        """Wear is a shadow cost on the schedule; the cost column must stay cash."""
        result = mvp_cost_minimiser(inputs_df=self._cycle_inputs(60.0), **self._params())
        net = result["grid_import_kwh"] - result["grid_export_kwh"]
        cash = np.where(
            net > 0,
            net * result["price"] / 100.0,
            net * result["export_price_pence"] / 100.0,
        ).sum()
        assert result["cost_gbp"].sum() == pytest.approx(cash, abs=1e-6)

    def test_negative_throughput_cost_raises(self):
        with pytest.raises(ValueError, match="throughput_cost"):
            mvp_cost_minimiser(
                inputs_df=self._cycle_inputs(60.0),
                throughput_cost_pence_per_kwh=-1.0,
            )

    def test_wear_tames_a_negative_price_block(self):
        """The live-pathology shape: 8h of negative prices, export positive.

        Free throughput churns the battery; priced throughput leaves the useful
        cycle (fill once, hold for the evening) and drops the rest.
        """
        n = 16
        prices = [-7.0, -5.0, -3.0] * 5 + [-1.0]
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2026-10-25 00:00", periods=n, freq="30min", tz="UTC"),
            "price": prices,
            "export_price": [1.5] * n,
            "demand": [0.1] * n,
            "pv_estimate": [0.0] * n,
        })

        free = mvp_cost_minimiser(
            inputs_df=inputs,
            **self._params(salvage_value_pence=20.0, throughput_cost_pence_per_kwh=0.0),
        )
        priced = mvp_cost_minimiser(
            inputs_df=inputs, **self._params(salvage_value_pence=20.0)
        )

        assert priced["batt_discharge_kwh"].sum() < free["batt_discharge_kwh"].sum() * 0.8
        # It must still fill up — the energy is needed later, not the point of
        # the trade — and the cash should barely move.
        assert priced["soc_kwh"].max() > 3.0
        assert priced["cost_gbp"].sum() <= 0.0


class TestGridDataQuality:
    """Edge cases the 2026-10-24 netting review asked to pin."""

    def _params(self, **overrides):
        params = dict(
            battery_capacity_kwh=10.0,
            initial_soc_pct=20.0,
            min_soc_pct=20.0,
            max_soc_pct=100.0,
            charge_power_kw=3.0,
            discharge_power_kw=3.0,
            salvage_value_pence=20.0,
        )
        params.update(overrides)
        return params

    def test_demand_spike_inside_an_inverted_slot_still_imports(self):
        """A kettle in a slot where export > import must not force an export.

        The either/or binary must not cap import below the household's own
        demand — this is the case the big-M bound has to get right.
        """
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [0.0, 0.0],
            "price": [0.5, 0.5],          # import...
            "export_price": [1.1, 1.1],   # ...but export pays more
            "demand": [4.0, 0.5],         # kettle, and the battery is at min SOC
        })
        result = mvp_cost_minimiser(inputs_df=inputs, **self._params())

        assert result["grid_import_kwh"].iloc[0] >= 3.9
        assert result["grid_export_kwh"].iloc[0] < 1e-6

    def test_negative_solar_estimate_stays_feasible(self):
        """A negative pv_estimate is nonsense, but it must not make the MILP infeasible."""
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=2, freq="30min", tz="UTC"),
            "pv_estimate": [-1.0, 0.0],
            "price": [0.5, 0.5],
            "export_price": [1.1, 1.1],
            "demand": [0.1, 0.1],
        })
        result = mvp_cost_minimiser(
            inputs_df=inputs, **self._params(initial_soc_pct=10.0)  # below min → forced charging
        )
        lhs = (
            result["pv_estimate"] + result["batt_discharge_kwh"]
            + result["grid_import_kwh"] - result["solar_spill_kwh"]
        )
        rhs = result["demand"] + result["batt_charge_kwh"] + result["grid_export_kwh"]
        np.testing.assert_allclose(lhs, rhs, rtol=1e-5, atol=1e-6)

    def test_slot_with_no_export_price_is_dropped_not_poisoned(self):
        """A missing export price must leave the horizon, not NaN the objective."""
        inputs = pd.DataFrame({
            "period_end": pd.date_range("2025-09-20", periods=4, freq="30min", tz="UTC"),
            "pv_estimate": [0.0] * 4,
            "price": [20.0] * 4,
            "export_price": [5.0, float("nan"), 5.0, 5.0],
            "demand": [0.5] * 4,
        })
        result = mvp_cost_minimiser(inputs_df=inputs, **self._params(initial_soc_pct=50.0))

        assert len(result) == 3
        assert np.isfinite(result["cost_gbp"]).all()



class TestTimeLimitedMilp:
    """A time-limited MILP must return a *feasible* incumbent, not fail the user.

    Cosy made inverted-spread slots routine (every cheap window has export >
    import), so the MILP now has ~35 binaries instead of a handful. On a slow
    Render instance that can hit the 20 s limit; failing closed surfaced as
    "Optimisation failed: user_limit" in the UI on 2026-11-09. A solver stopped
    before finding a feasible point also reports user_limit with a junk vector,
    so the incumbent is bounds-checked rather than trusted.
    """

    class _Var:
        def __init__(self, value):
            self.value = value

    def _check(self, **overrides):
        from app.core.optimiser import _incumbent_is_usable

        args = dict(
            direction=self._Var([0.0, 1.0]),
            soc=self._Var([1.0, 2.0]),
            b_charge=self._Var([0.0, 0.0]),
            b_discharge=self._Var([0.0, 0.0]),
            g_import=self._Var([0.0, 0.0]),
            g_export=self._Var([0.0, 0.0]),
            soc_min_kwh=1.0,
            soc_max_kwh=5.0,
            init_soc_kwh=2.5,
            eta_c=0.95,
            max_charge_energy=1.5,
            max_discharge_energy=1.5,
        )
        args.update(overrides)
        return _incumbent_is_usable(**args)

    def test_accepts_feasible_incumbent(self):
        assert self._check()

    def test_rejects_fractional_binary(self):
        assert not self._check(direction=self._Var([0.0, 0.5]))

    def test_rejects_soc_below_floor(self):
        # The 1 ms failure mode: solver returns all zeros, SOC 0% vs 20% floor.
        assert not self._check(soc=self._Var([0.0, 0.0]))

    def test_rejects_negative_or_oversized_flows(self):
        assert not self._check(b_charge=self._Var([-0.1, 0.0]))
        assert not self._check(b_discharge=self._Var([2.0, 0.0]))

    def test_rejects_missing_or_nan_values(self):
        assert not self._check(soc=self._Var(None))
        assert not self._check(g_import=self._Var([float("nan"), 0.0]))
