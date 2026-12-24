from fastapi import APIRouter, Depends, HTTPException, Header
import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pydantic import BaseModel
from typing import Optional

from app.core.auth import verify_token
from app.core.version import build_info
from app.core.optimiser import mvp_cost_minimiser, resolve_salvage_value_pence
from app.services.data_provider import (
    get_optimiser_inputs, get_user_site, create_site,
    create_battery, get_user_battery, update_battery_provider_config,
    update_battery_config, get_battery_realtime, update_site_holiday
)
from app.services.optimisation_runs import persist_optimisation_run, mark_run_status
from app.services.tariff import get_active_tariff, upsert_tariff, resolve_prices
from app.services import octopus
from app.services.foxess import classify_optimiser_output, classify_and_push
from app.services.event_detector import detect_events
from app.models.demandevent import DemandEvent, DemandDayInventory
from app.core.database import SessionLocal

router = APIRouter()

# Canonical battery defaults. Fallbacks only — the saved battery row is the
# source of truth; these apply when a user has no battery row yet or a field is
# missing. Matches Tom's 5 kWh setup (2 kW max charge, measured 2026-12-24:
# the FoxESS EP5 BMS caps charging at ~10 A / 2.05 kW despite the inverter's
# 40 A setting) and the docs (RUN_LOCALLY.md, README.md).
DEFAULT_BATTERY = {
    "capacity_kwh": 5.0,
    "max_charge_kw": 2.0,
    "max_discharge_kw": 3.0,
    "min_soc_pct": 20.0,
    "max_soc_pct": 100.0,
}


def _resolve_battery_param(req_value, battery, key):
    """Explicit request value wins, else the saved battery row, else the default.

    Uses `is not None` (not truthiness) so an explicit 0 survives — e.g. a user
    who genuinely wants min_soc_pct=0 rather than the default 20.
    """
    if req_value is not None:
        return req_value
    if battery and battery.get(key) is not None:
        return battery.get(key)
    return DEFAULT_BATTERY[key]


@router.get("/health")
def health():
    """Liveness plus the deployed build.

    The build fields matter: Render keeps the previous instance serving after a
    failed build, so a bare 200 does not mean the latest commit is live. The
    `sentry` flag confirms the error-monitoring DSN reached the running process.
    """
    return {"status": "ok", **build_info(), "sentry": bool(os.environ.get("SENTRY_DSN"))}


@router.get("/version")
def version():
    """Which commit/branch this process is running (and when it booted)."""
    return build_info()


# --- Site management ---

@router.get("/sites/me")
def get_my_site(user: dict = Depends(verify_token)):
    """Return the authenticated user's site, or 404 if none exists."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found. Complete setup first.")
    return {"site": site}


class CreateSiteRequest(BaseModel):
    name: str = "Home"
    timezone: str = "Europe/London"

@router.post("/sites")
def post_site(req: CreateSiteRequest, user: dict = Depends(verify_token)):
    """Create a new site for the authenticated user."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")

    existing = get_user_site(user_id)
    if existing:
        raise HTTPException(status_code=409, detail="Site already exists")

    site = create_site(user_id, req.name, req.timezone)
    return {"site": site}


class UpdateSiteRequest(BaseModel):
    holiday_mode: bool | None = None
    holiday_until: datetime | None = None


@router.patch("/sites/me")
def patch_my_site(req: UpdateSiteRequest, user: dict = Depends(verify_token)):
    """Update household settings on the authenticated user's site (holiday mode).

    Uses exclude_unset so an explicit `holiday_until: null` clears the date
    while omitting the field leaves it unchanged.
    """
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found. Complete setup first.")
    updates = req.model_dump(exclude_unset=True)
    if not updates:
        return {"site": site}
    updated = update_site_holiday(str(site["id"]), updates)
    if not updated:
        raise HTTPException(status_code=400, detail="No holiday settings to update")
    return {"site": updated}


# --- Battery config ---

class CreateBatteryRequest(BaseModel):
    site_id: str
    capacity_kwh: float = 5.0
    max_charge_kw: float = 2.0
    max_discharge_kw: float = 3.0
    min_soc_pct: float = 20.0
    max_soc_pct: float = 100.0
    provider_type: str = "foxess"
    provider_config: dict | None = None

@router.post("/batteries")
def post_battery(req: CreateBatteryRequest, user: dict = Depends(verify_token)):
    """Create battery config for a site."""
    user_id = user.get("sub")
    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found")
    if str(site["id"]) != req.site_id:
        raise HTTPException(status_code=403, detail="Not your site")

    battery = create_battery(
        site_id=req.site_id,
        capacity_kwh=req.capacity_kwh,
        max_charge_kw=req.max_charge_kw,
        max_discharge_kw=req.max_discharge_kw,
        min_soc_pct=req.min_soc_pct,
        max_soc_pct=req.max_soc_pct,
        provider_type=req.provider_type,
        provider_config=req.provider_config,
    )
    return {"battery": battery}


class UpdateBatteryRequest(BaseModel):
    capacity_kwh: float | None = None
    max_charge_kw: float | None = None
    max_discharge_kw: float | None = None
    min_soc_pct: float | None = None
    max_soc_pct: float | None = None
    auto_push_enabled: bool | None = None

def _get_battery_for_user(user_id: str) -> dict:
    """Return the user's battery, mapping credential/decrypt failures to HTTP errors."""
    try:
        battery = get_user_battery(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"Battery credentials error: {exc}") from exc
    if not battery:
        raise HTTPException(status_code=404, detail="No battery found. Complete setup first.")
    return battery

@router.put("/batteries/me")
def put_my_battery(req: UpdateBatteryRequest, user: dict = Depends(verify_token)):
    """Update the authenticated user's battery config."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    battery = _get_battery_for_user(user_id)
    from app.services.data_provider import update_battery_config
    try:
        updated = update_battery_config(battery["id"], req.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"Battery credentials error: {exc}") from exc
    return {"battery": updated}


@router.get("/batteries/me")
def get_my_battery(user: dict = Depends(verify_token)):
    """Return the authenticated user's battery config."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    battery = _get_battery_for_user(user_id)
    return {"battery": battery}


class UpdateProviderConfigRequest(BaseModel):
    solcast_api_key: str | None = None
    solcast_system_id: str | None = None
    foxess_api_key: str | None = None
    foxess_device_sn: str | None = None
    # Octopus heat-pump telemetry (developer API key -> Kraken token)
    octopus_api_key: str | None = None
    octopus_account_number: str | None = None

@router.put("/batteries/me/provider_config")
def put_provider_config(req: UpdateProviderConfigRequest, user: dict = Depends(verify_token)):
    """Update the authenticated user's API credentials in provider_config."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    battery = _get_battery_for_user(user_id)

    # Merge with existing config. Blank/None fields mean "leave unchanged" —
    # filtering after the merge would let an empty form field erase a saved
    # credential (the wizard and settings both send the fields they know about).
    existing = battery.get("provider_config") or {}
    updates = req.model_dump(exclude_unset=True)
    updates = {k: v for k, v in updates.items() if v is not None and v != ""}
    merged = {**existing, **updates}

    try:
        updated = update_battery_provider_config(str(battery["id"]), merged)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"Battery credentials error: {exc}") from exc
    return {"battery": updated}


# --- Tariff config ---

class CreateTariffRequest(BaseModel):
    site_id: str
    import_type: str = "agile"
    export_type: str = "agile"
    config_json: dict | None = None


class TariffUpdateRequest(BaseModel):
    import_type: str = "agile"
    export_type: str = "agile"
    config_json: dict | None = None


def _live_rate_summary(tariff: dict) -> dict | None:
    """Best-effort current Octopus rates for the configured product/region."""
    if tariff["import_type"] != "cosy":
        return None
    now = datetime.now(timezone.utc)
    rates = octopus.get_standard_unit_rates(
        tariff["import"]["product_code"],
        tariff["region_code"],
        now,
        now + timedelta(hours=48),
    )
    if not rates:
        return None
    distinct = sorted({round(r["pence"], 2) for r in rates})
    return {
        "product_code": tariff["import"]["product_code"],
        "region_code": tariff["region_code"],
        "distinct_pence": distinct,
    }


@router.get("/tariff")
def get_tariff(include_live: bool = False, user: dict = Depends(verify_token)):
    """The site's active import/export tariff.

    ``include_live=true`` also asks Octopus for the currently published rates —
    the Settings page uses it to show what the optimiser will really use.
    """
    site = get_user_site(user.get("sub"))
    if not site:
        raise HTTPException(status_code=404, detail="No site found")
    tariff = get_active_tariff(str(site["id"]))
    return {
        "tariff": tariff,
        "live_rates": _live_rate_summary(tariff) if include_live else None,
    }


@router.put("/tariff")
def put_tariff(req: TariffUpdateRequest, user: dict = Depends(verify_token)):
    """Create or replace the authenticated user's tariff (switch tariffs)."""
    site = get_user_site(user.get("sub"))
    if not site:
        raise HTTPException(status_code=404, detail="No site found")
    try:
        tariff = upsert_tariff(
            str(site["id"]), req.import_type, req.export_type, req.config_json
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"tariff": tariff, "live_rates": _live_rate_summary(tariff)}


@router.post("/tariffs")
def post_tariff(req: CreateTariffRequest, user: dict = Depends(verify_token)):
    """Create/replace a tariff config for a site (setup wizard)."""
    user_id = user.get("sub")
    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found")
    if str(site["id"]) != req.site_id:
        raise HTTPException(status_code=403, detail="Not your site")

    try:
        tariff = upsert_tariff(
            req.site_id, req.import_type, req.export_type, req.config_json
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"tariff": tariff}


@router.get("/tariff/prices")
def get_prices(user: dict = Depends(verify_token)):
    """Effective import prices (tariff-aware) and Agile export prices.

    Covers from local midnight today through +48 h so the chart can draw the
    price line across history and the plan. Cosy import prices are known for the
    whole window; Outgoing Agile export prices only where published.
    """
    from sqlalchemy import text
    from app.core.database import SessionLocal
    import pandas as pd

    site = get_user_site(user.get("sub"))
    if not site:
        raise HTTPException(status_code=404, detail="No site found")
    tariff = get_active_tariff(str(site["id"]))

    now = datetime.now(timezone.utc)
    start = pd.Timestamp(now).tz_convert("Europe/London").normalize().tz_convert("UTC")
    index = pd.date_range(start, pd.Timestamp(now) + pd.Timedelta(hours=48), freq="30min")

    session = SessionLocal()
    try:
        result = session.execute(text("""
            SELECT period_end, import_price, export_price
            FROM agile_rates
            WHERE period_end >= :start AND period_end <= :end
            ORDER BY period_end
        """), {"start": index.min().to_pydatetime(), "end": index.max().to_pydatetime()})
        published = {}
        for r in result.mappings().all():
            pe = r["period_end"]
            if pe.tzinfo is None:
                pe = pe.replace(tzinfo=timezone.utc)
            published[pd.Timestamp(pe).tz_convert("UTC")] = (
                float(r["import_price"]), float(r["export_price"])
            )
    finally:
        session.close()

    agile_import = pd.Series([published.get(ts, (None, None))[0] for ts in index])
    agile_export = pd.Series([published.get(ts, (None, None))[1] for ts in index])
    import_prices, export_prices, is_synthetic = resolve_prices(
        tariff, pd.Series(index), agile_import=agile_import, agile_export=agile_export
    )

    rows = []
    for ts, imp, exp, synthetic in zip(index, import_prices, export_prices, is_synthetic):
        rows.append({
            "period_end": ts.isoformat(),
            "import_price": float(imp),
            "export_price": float(exp),
            "is_synthetic": bool(synthetic),
        })
    return {"prices": rows, "tariff": {"import_type": tariff["import_type"],
                                       "export_type": tariff["export_type"]}}


# --- Real-time battery data ---

@router.get("/battery/realtime")
def get_realtime(user: dict = Depends(verify_token)):
    """Fetch real-time SOC and last 4 hours of history from FoxESS."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    data = get_battery_realtime(user_id)
    return data


# --- Optimiser ---

class MVPOptimiseRequest(BaseModel):
    pv_system_id: str | None = None
    battery_capacity_kwh: float | None = None
    initial_soc_pct: float | None = None
    min_soc_pct: float | None = None
    max_soc_pct: float | None = None
    charge_power_kw: float | None = None
    discharge_power_kw: float | None = None



@router.post("/optimise/mvp")
def optimise_mvp(req: MVPOptimiseRequest, user: dict = Depends(verify_token)):
    """
    MVP optimiser endpoint: compute optimal battery dispatch schedule for lowest cost.
    Scoped to the authenticated user's site.
    """
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")

    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found. Complete setup first.")

    # Battery parameters come from the saved battery row (single source of
    # truth), with explicit request values as overrides — never a hardcoded
    # 5 kWh / 3 kW. Previously the frontend had to remember to send these and
    # the model defaults silently mis-optimised any battery that wasn't
    # 5 kWh / 2 kW charge / 3 kW discharge / 20–100%.
    battery = get_user_battery(user_id)
    batt_capacity = _resolve_battery_param(req.battery_capacity_kwh, battery, "capacity_kwh")
    batt_min_soc = _resolve_battery_param(req.min_soc_pct, battery, "min_soc_pct")
    batt_max_soc = _resolve_battery_param(req.max_soc_pct, battery, "max_soc_pct")
    batt_charge_kw = _resolve_battery_param(req.charge_power_kw, battery, "max_charge_kw")
    batt_discharge_kw = _resolve_battery_param(req.discharge_power_kw, battery, "max_discharge_kw")

    if batt_min_soc >= batt_max_soc:
        raise HTTPException(status_code=400, detail="min_soc_pct must be less than max_soc_pct")

    # Initial SOC is the one thing the backend cannot know without live data:
    # an explicit value wins, else read live SOC from FoxESS. Refuse to guess —
    # optimising from a made-up SOC produces a wrong schedule.
    initial_soc = req.initial_soc_pct
    if initial_soc is None:
        initial_soc = get_battery_realtime(user_id).get("soc_pct")
    if initial_soc is None:
        raise HTTPException(
            status_code=400,
            detail="Initial SOC required: live SOC is unavailable (no FoxESS credentials or a data gap). Set an initial SOC and run again.",
        )

    try:
        inputs = get_optimiser_inputs(str(site["id"]))

        if inputs.empty:
            raise HTTPException(
                status_code=400,
                detail="NO_DATA: No forecast data available yet. This usually means your Solcast and FoxESS API credentials haven't been configured. Please add them in your site settings."
            )
    
        schedule = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=batt_capacity,
            initial_soc_pct=initial_soc,
            min_soc_pct=batt_min_soc,
            max_soc_pct=batt_max_soc,
            charge_power_kw=batt_charge_kw,
            discharge_power_kw=batt_discharge_kw,
        )

        # The schedule spans the full 48h horizon including a backfilled-price
        # tail (marked `is_synthetic`). The summary covers real (published) data
        # only, but the full schedule is returned so the UI can optionally show
        # the estimated tail (e.g. a test-env toggle that doesn't exist in prod).
        real_schedule = schedule
        if "is_synthetic" in schedule.columns:
            real_schedule = schedule[~schedule["is_synthetic"].astype(bool)]

        # Compute summary stats (over real data only)
        total_cost = float(real_schedule["cost_gbp"].sum())
        total_solar = float(real_schedule["pv_estimate"].sum())
        total_demand = float(real_schedule["demand"].sum())
        total_import = float(real_schedule["grid_import_kwh"].sum())
        total_export = float(real_schedule["grid_export_kwh"].sum())
        if "export_price_pence" in real_schedule.columns:
            total_export_revenue = float((real_schedule["grid_export_kwh"] * real_schedule["export_price_pence"] / 100.0).sum())
        else:
            total_export_revenue = 0.0

        schedule_records = schedule.to_dict(orient="records")
        for r in schedule_records:
            if "is_synthetic" in r:
                r["is_synthetic"] = bool(r["is_synthetic"])

        return {
            "status": "success",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "total_cost_gbp": total_cost,
                "total_solar_kwh": total_solar,
                "total_demand_kwh": total_demand,
                "total_grid_import_kwh": total_import,
                "total_grid_export_kwh": total_export,
                "total_grid_export_revenue_gbp": total_export_revenue,
            },
            "schedule": schedule_records,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Optimisation failed: {str(e)}")


class PushScheduleRequest(BaseModel):
    battery_capacity_kwh: float | None = None
    min_soc_pct: float | None = None
    max_soc_pct: float | None = None
    charge_power_kw: float | None = None
    discharge_power_kw: float | None = None
    preview: bool = False  # If true, classify + return groups without pushing


@router.post("/optimise/push")
def optimise_and_push(req: PushScheduleRequest, user: dict = Depends(verify_token)):
    """Run optimiser and push the resulting schedule to the FoxESS inverter."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")

    battery = get_user_battery(user_id)
    if not battery:
        raise HTTPException(status_code=404, detail="No battery found. Complete setup first.")

    config = battery.get("provider_config") or {}
    foxess_key = config.get("foxess_api_key")
    device_sn = config.get("foxess_device_sn")
    if not foxess_key or not device_sn:
        raise HTTPException(status_code=400, detail="FoxESS credentials not configured. Add them in Settings.")

    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found. Complete setup first.")

    # 1. Get live SOC
    realtime = get_battery_realtime(user_id)
    soc_pct = realtime.get("soc_pct")
    if soc_pct is None:
        error = realtime.get("error", "Could not fetch live SOC from FoxESS")
        raise HTTPException(status_code=400, detail=f"Live SOC unavailable: {error}")

    # Use battery config as defaults — don't hardcode
    batt_capacity = _resolve_battery_param(req.battery_capacity_kwh, battery, "capacity_kwh")
    batt_min_soc = _resolve_battery_param(req.min_soc_pct, battery, "min_soc_pct")
    batt_max_soc = _resolve_battery_param(req.max_soc_pct, battery, "max_soc_pct")
    batt_charge_kw = _resolve_battery_param(req.charge_power_kw, battery, "max_charge_kw")
    batt_discharge_kw = _resolve_battery_param(req.discharge_power_kw, battery, "max_discharge_kw")

    # 2. Run optimiser
    run_id = None
    try:
        inputs = get_optimiser_inputs(str(site["id"]))
        if inputs.empty:
            raise HTTPException(status_code=400, detail="No forecast data available. Check Solcast/FoxESS credentials.")

        # The salvage value drives every charge/export decision in the plan, so
        # resolve it once and hand the same number to the optimiser and the run
        # record — the audit trail then shows the objective that produced it.
        salvage_pence = resolve_salvage_value_pence(inputs)

        schedule = mvp_cost_minimiser(
            inputs_df=inputs,
            battery_capacity_kwh=batt_capacity,
            initial_soc_pct=soc_pct,
            min_soc_pct=batt_min_soc,
            max_soc_pct=batt_max_soc,
            charge_power_kw=batt_charge_kw,
            discharge_power_kw=batt_discharge_kw,
            salvage_value_pence=salvage_pence,
        )

        # Persist the plan (not just the push). The cost estimate covers the
        # whole horizon; the "_real" variant excludes synthetic slots so a
        # 90-day comparison doesn't change denominator with the price feed.
        real_schedule = schedule
        if "is_synthetic" in schedule.columns:
            real_schedule = schedule[~schedule["is_synthetic"].astype(bool)]
        run_id = persist_optimisation_run(
            str(site["id"]),
            schedule,
            trigger_source="preview" if req.preview else "manual_push",
            initial_soc_pct=soc_pct,
            battery_capacity_kwh=batt_capacity,
            total_cost_estimate=float(schedule["cost_gbp"].sum()),
            total_cost_estimate_real=float(real_schedule["cost_gbp"].sum()),
            salvage_value_pence=salvage_pence,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Optimisation failed: {str(e)}")

    # 3. Classify and push to inverter
    from datetime import timezone as _tz
    now = datetime.now(_tz.utc)

    # Classify first so we can show the groups
    remain_mode = None
    try:
        from app.services.foxess import (
            init_api as _init_api,
            get_device_remain_mode,
            get_max_schedule_groups,
            post_process_groups,
        )
        import foxesscloud.openapi as _f

        _init_api(foxess_key)
        _f.device_sn = device_sn
        max_groups = get_max_schedule_groups()

        groups = classify_optimiser_output(
            result_df=schedule,
            threshold=0.05,
            from_time=now,
            max_hours=24.0,
            min_soc_pct=batt_min_soc,
            max_soc_pct=batt_max_soc,
            rated_power_w=batt_charge_kw * 1000,
            local_tz=site.get("timezone", "Europe/London"),
        )

        # Fall back to SelfUse (FoxESS default) if the device can't report its
        # remain mode — e.g. right after a push that wiped the remain-mode group.
        # Then drop remain-equivalent instructions, split at midnight, merge to
        # the device limit (holds are never merged into a forced group) and
        # append the remain-mode group. Same pure pipeline the cron path uses.
        remain_mode = get_device_remain_mode(foxess_key, device_sn) or "SelfUse"
        groups = post_process_groups(
            groups,
            remain_mode=remain_mode,
            min_soc_pct=batt_min_soc,
            max_groups=max_groups,
        )

        if req.preview:
            # Preview mode: return instructions only (the remain group is
            # reported separately in the response) and don't push.
            pushed = False
            groups = [g for g in groups if not g.get("isRemainMode")]
        else:
            from app.services.foxess import push_schedule_to_device
            # Push to device (retries transient 41203 "Operation timed out" etc.)
            result = push_schedule_to_device(foxess_key, device_sn, groups)
            if not result["pushed"]:
                err = result.get("errno")
                msg = result.get("msg")
                detail = f"FoxESS push failed: errno={err}" if err else f"FoxESS push failed: {msg or 'unknown error'}"
                if msg:
                    detail += f" ({msg})"
                raise HTTPException(status_code=502, detail=detail)
            pushed = True
    except Exception as e:
        groups = []
        pushed = False
        push_error = str(e)
        if req.preview:
            # A failed preview must say so. This used to fall through to the
            # success return with an empty group list: the dashboard showed
            # "0 instructions" and no error, indistinguishable from a plan that
            # genuinely has nothing to do (seen 2026-10-24, first Preview press).
            mark_run_status(run_id, "push_failed")
            raise HTTPException(status_code=502, detail=f"Preview failed: {push_error}")

    if not pushed and not req.preview:
        mark_run_status(run_id, "push_failed")
        raise HTTPException(status_code=502, detail=f"FoxESS push failed: {push_error}")
    mark_run_status(run_id, "ok")

    # Build human-readable summary of each group (exclude the implicit
    # full-day remain-mode group — it's reported separately as remain_mode)
    group_summaries = []
    for g in groups:
        if g.get("isRemainMode"):
            continue
        mode = g.get("workMode", "?")
        start = f"{g['startHour']:02d}:{g['startMinute']:02d}"
        end = f"{g['endHour']:02d}:{g['endMinute']:02d}"
        params = g.get("extraParam", {})
        desc = f"{start}–{end} {mode}"
        if mode in ("ForceCharge", "ForceDischarge"):
            desc += f" (fdPwr={params.get('fdPwr', '?')}W, fdSoc={params.get('fdSoc', '?')}%)"
        if mode == "ForceCharge":
            desc += f" (maxSoc={params.get('maxSoc', '?')}%)"
        group_summaries.append({
            "start": start,
            "end": end,
            "mode": mode,
            "extraParam": params,
            "description": desc,
        })

    return {
        "status": "success",
        "pushed": pushed if not req.preview else False,
        "preview": req.preview,
        "run_id": run_id,
        "groups_sent": len(group_summaries),
        "soc_at_push": soc_pct,
        "generated_at": now.isoformat(),
        "remain_mode": remain_mode if req.preview else None,
        "groups": group_summaries,
    }


# --- Internal endpoint for Edge Function calls (service-to-service) ---

INTERNAL_API_KEY = os.environ.get("INTERNAL_API_KEY")


def verify_internal_key(x_internal_key: Optional[str] = Header(None)):
    """Verify internal API key for service-to-service calls."""
    if not INTERNAL_API_KEY:
        raise HTTPException(status_code=500, detail="INTERNAL_API_KEY not configured")
    if x_internal_key != INTERNAL_API_KEY:
        raise HTTPException(status_code=403, detail="Invalid internal API key")


class InternalOptimiseRequest(BaseModel):
    user_id: str
    battery_capacity_kwh: float = 5.0
    initial_soc_pct: float = 50.0
    min_soc_pct: float = 20.0
    max_soc_pct: float = 100.0
    charge_power_kw: float = 2.0
    discharge_power_kw: float = 3.0


@router.post("/internal/optimise")
def internal_optimise(req: InternalOptimiseRequest, _: dict = Depends(verify_internal_key)):
    """Internal endpoint: run optimiser for a user. Called by Edge Functions."""
    site = get_user_site(req.user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found for user")

    inputs = get_optimiser_inputs(str(site["id"]))
    if inputs.empty:
        raise HTTPException(status_code=400, detail="No forecast data available")

    salvage_pence = resolve_salvage_value_pence(inputs)

    schedule = mvp_cost_minimiser(
        inputs_df=inputs,
        battery_capacity_kwh=req.battery_capacity_kwh,
        initial_soc_pct=req.initial_soc_pct,
        min_soc_pct=req.min_soc_pct,
        max_soc_pct=req.max_soc_pct,
        charge_power_kw=req.charge_power_kw,
        discharge_power_kw=req.discharge_power_kw,
        salvage_value_pence=salvage_pence,
    )

    # Persist the plan so the pushed schedule can be tied back to what was
    # planned, and so plans can be scored against actuals later. The Edge
    # Function flips `status` once it knows whether the push landed.
    real_schedule = schedule
    if "is_synthetic" in schedule.columns:
        real_schedule = schedule[~schedule["is_synthetic"].astype(bool)]
    run_id = persist_optimisation_run(
        str(site["id"]),
        schedule,
        trigger_source="cron",
        initial_soc_pct=req.initial_soc_pct,
        battery_capacity_kwh=req.battery_capacity_kwh,
        total_cost_estimate=float(schedule["cost_gbp"].sum()),
        total_cost_estimate_real=float(real_schedule["cost_gbp"].sum()),
        salvage_value_pence=salvage_pence,
    )

    return {
        "status": "success",
        "run_id": run_id,
        "salvage_value_pence": salvage_pence,
        "schedule": schedule.to_dict(orient="records"),
    }


# --- Demand events (appliance labelling) ---

class CreateEventRequest(BaseModel):
    appliance: str
    start_time: datetime
    end_time: Optional[datetime] = None
    status: str = "confirmed"
    energy_kwh: Optional[float] = None
    source: str = "manual"
    cleanliness: Optional[str] = None
    target_temp: Optional[float] = None
    start_temp: Optional[float] = None
    notes: Optional[str] = None


class UpdateEventRequest(BaseModel):
    appliance: Optional[str] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    status: Optional[str] = None
    energy_kwh: Optional[float] = None
    source: Optional[str] = None
    cleanliness: Optional[str] = None
    target_temp: Optional[float] = None
    start_temp: Optional[float] = None
    notes: Optional[str] = None


class InventoryRequest(BaseModel):
    appliances: list[str] = []
    notes: Optional[str] = None


# Allowed values for cleanliness. Kept in the schema layer (not the DB) so the
# API can validate and the frontend has one source of truth to mirror.
CLEANLINESS_VALUES = {"clean", "unsure", "contaminated"}


def _to_utc(dt: datetime) -> datetime:
    from zoneinfo import ZoneInfo
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ZoneInfo("Europe/London")).astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def _event_to_dict(e: DemandEvent) -> dict:
    return {
        "id": str(e.id),
        "site_id": str(e.site_id),
        "appliance": e.appliance,
        "start_time": e.start_time.isoformat() if e.start_time else None,
        "end_time": e.end_time.isoformat() if e.end_time else None,
        "status": e.status,
        "energy_kwh": e.energy_kwh,
        "source": e.source,
        "cleanliness": e.cleanliness,
        "target_temp": e.target_temp,
        "start_temp": e.start_temp,
        "notes": e.notes,
    }


def _get_site_id(user: dict):
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site found. Complete setup first.")
    return site["id"]


@router.get("/events")
def list_events(user: dict = Depends(verify_token)):
    """List the user's labelled demand events (newest first)."""
    site_id = _get_site_id(user)
    session = SessionLocal()
    try:
        events = (
            session.query(DemandEvent)
            .filter(DemandEvent.site_id == site_id)
            .order_by(DemandEvent.start_time.desc())
            .all()
        )
        return {"events": [_event_to_dict(e) for e in events]}
    finally:
        session.close()


@router.get("/events/detect")
def get_detected_events(days: int = 7, user: dict = Depends(verify_token)):
    """Detect candidate appliance events (floor-baseline residual) for review."""
    site_id = _get_site_id(user)
    return {"events": detect_events(str(site_id), days=days)}


@router.post("/events")
def create_event(req: CreateEventRequest, user: dict = Depends(verify_token)):
    site_id = _get_site_id(user)
    if req.cleanliness is not None and req.cleanliness not in CLEANLINESS_VALUES:
        raise HTTPException(status_code=422, detail=f"cleanliness must be one of {sorted(CLEANLINESS_VALUES)}")
    session = SessionLocal()
    try:
        e = DemandEvent(
            site_id=site_id,
            appliance=req.appliance,
            start_time=_to_utc(req.start_time),
            end_time=_to_utc(req.end_time) if req.end_time else None,
            status=req.status,
            energy_kwh=req.energy_kwh,
            source=req.source,
            cleanliness=req.cleanliness,
            target_temp=req.target_temp,
            start_temp=req.start_temp,
            notes=req.notes,
        )
        session.add(e)
        session.commit()
        session.refresh(e)
        return {"event": _event_to_dict(e)}
    finally:
        session.close()


@router.patch("/events/{event_id}")
def update_event(event_id: str, req: UpdateEventRequest, user: dict = Depends(verify_token)):
    import uuid as _uuid
    site_id = _get_site_id(user)
    session = SessionLocal()
    try:
        try:
            e = session.get(DemandEvent, _uuid.UUID(event_id))
        except ValueError:
            raise HTTPException(status_code=404, detail="Event not found")
        if not e:
            raise HTTPException(status_code=404, detail="Event not found")
        if str(e.site_id) != str(site_id):
            raise HTTPException(status_code=403, detail="Not your event")
        data = req.model_dump(exclude_unset=True)
        if data.get("cleanliness") is not None and data["cleanliness"] not in CLEANLINESS_VALUES:
            raise HTTPException(status_code=422, detail=f"cleanliness must be one of {sorted(CLEANLINESS_VALUES)}")
        if data.get("start_time") is not None:
            data["start_time"] = _to_utc(data["start_time"])
        if "end_time" in data:
            data["end_time"] = _to_utc(data["end_time"]) if data["end_time"] is not None else None
        for k, v in data.items():
            setattr(e, k, v)
        session.commit()
        session.refresh(e)
        return {"event": _event_to_dict(e)}
    finally:
        session.close()


@router.delete("/events/{event_id}")
def delete_event(event_id: str, user: dict = Depends(verify_token)):
    import uuid as _uuid
    site_id = _get_site_id(user)
    session = SessionLocal()
    try:
        try:
            e = session.get(DemandEvent, _uuid.UUID(event_id))
        except ValueError:
            raise HTTPException(status_code=404, detail="Event not found")
        if not e:
            raise HTTPException(status_code=404, detail="Event not found")
        if str(e.site_id) != str(site_id):
            raise HTTPException(status_code=403, detail="Not your event")
        session.delete(e)
        session.commit()
        return {"deleted": event_id}
    finally:
        session.close()


# --- Daily appliance inventory ("what ran today") ---
#
# The per-window event card can't tell whether a window was contaminated when it
# is chosen; a per-day inventory can. A day whose inventory is a single appliance
# makes every detected window that day provably clean — the primary filter for
# Phase 2 template fitting.

def _inventory_to_dict(r: DemandDayInventory) -> dict:
    return {
        "day": r.day.isoformat(),
        "appliances": r.appliances or [],
        "notes": r.notes,
    }


@router.get("/events/inventory")
def list_inventory(days: int = 14, user: dict = Depends(verify_token)):
    """List day inventories for the last `days` local days (newest first)."""
    site_id = _get_site_id(user)
    today = datetime.now(ZoneInfo("Europe/London")).date()
    start = today - timedelta(days=max(days, 1) - 1)
    session = SessionLocal()
    try:
        rows = (
            session.query(DemandDayInventory)
            .filter(
                DemandDayInventory.site_id == site_id,
                DemandDayInventory.day >= start,
                DemandDayInventory.day <= today,
            )
            .order_by(DemandDayInventory.day.desc())
            .all()
        )
        return {"days": [_inventory_to_dict(r) for r in rows]}
    finally:
        session.close()


@router.put("/events/inventory/{day}")
def upsert_inventory(day: date, req: InventoryRequest, user: dict = Depends(verify_token)):
    """Create or replace the appliance inventory for a local calendar day."""
    site_id = _get_site_id(user)
    session = SessionLocal()
    try:
        row = (
            session.query(DemandDayInventory)
            .filter(
                DemandDayInventory.site_id == site_id,
                DemandDayInventory.day == day,
            )
            .one_or_none()
        )
        if row is None:
            row = DemandDayInventory(site_id=site_id, day=day)
            session.add(row)
        row.appliances = list(req.appliances)
        row.notes = req.notes
        row.updated_at = datetime.now(timezone.utc)
        session.commit()
        session.refresh(row)
        return {"day": _inventory_to_dict(row)}
    finally:
        session.close()


# --- Cost history -----------------------------------------------------------
# "What did the kit save, and how much of that is the optimiser?"
# Four layers, priced at the tariff actually in force (site_tariff_history):
# no kit -> solar only -> self-use battery -> actual.

from app.services import cost_history as cost_history_service  # noqa: E402

_WINDOW_DAYS = {"today": 1, "7d": 7, "30d": 30, "365d": 365}


@router.post("/internal/refresh-cost-history")
def internal_refresh_cost_history(days: int = 7, _: dict = Depends(verify_internal_key)):
    """Recompute recent days of cost history for every site. Called by pg_cron.

    A rolling window (default 7 days) because supplier half-hourly data settles
    late and can be revised for a couple of days. Idempotent.
    """
    return {"refreshed": cost_history_service.refresh_recent(days)}


@router.get("/history/summary")
def get_history_summary(window: str = "30d", user: dict = Depends(verify_token)):
    """Aggregate savings for today / 7d / 30d / 365d / all.

    ``total_value_gbp`` is what the kit saved against buying everything from the
    grid; it splits into ``solar_value_gbp``, ``battery_value_gbp`` (the battery
    under dumb self-use control) and ``optimiser_value_gbp`` (what smart dispatch
    added on top of that).
    """
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site configured")

    today = datetime.now(ZoneInfo(site.get("timezone") or "Europe/London")).date()
    if window == "all":
        since = None
    elif window in _WINDOW_DAYS:
        since = today - timedelta(days=_WINDOW_DAYS[window] - 1)
    else:
        raise HTTPException(status_code=400, detail="window must be today, 7d, 30d, 365d or all")

    data = cost_history_service.summary(str(site["id"]), since=since)
    return {"window": window, "site_id": str(site["id"]), **data}


@router.get("/history/daily")
def get_history_daily(from_date: str | None = None, to_date: str | None = None,
                      user: dict = Depends(verify_token)):
    """Per-day rows for the chart. Defaults to the last 30 days."""
    user_id = user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: no user sub")
    site = get_user_site(user_id)
    if not site:
        raise HTTPException(status_code=404, detail="No site configured")

    tz = ZoneInfo(site.get("timezone") or "Europe/London")
    today = datetime.now(tz).date()
    try:
        start = date.fromisoformat(from_date) if from_date else today - timedelta(days=29)
        end = date.fromisoformat(to_date) if to_date else today
    except ValueError:
        raise HTTPException(status_code=400, detail="dates must be YYYY-MM-DD")
    if end < start:
        raise HTTPException(status_code=400, detail="to_date before from_date")

    from sqlalchemy import text as _text
    session = SessionLocal()
    try:
        rows = session.execute(
            _text(
                """SELECT day, import_kwh, export_kwh, pv_kwh, load_kwh,
                          import_cost_gbp, export_income_gbp, standing_gbp, net_cost_gbp,
                          nokit_cost_gbp, solar_only_cost_gbp, selfuse_cost_gbp,
                          flex_income_gbp, solar_value_gbp, battery_value_gbp, optimiser_value_gbp,
                          total_value_gbp, (total_value_gbp + flex_income_gbp) AS total_value_incl_flex_gbp,
                          soc_min_pct, soc_max_pct, covered_slots, expected_slots, source
                   FROM daily_cost_summary
                   WHERE site_id = :sid AND day >= :start AND day <= :end
                   ORDER BY day"""
            ),
            {"sid": str(site["id"]), "start": start, "end": end},
        ).mappings().all()
    finally:
        session.close()

    periods = cost_history_service.get_tariff_periods(str(site["id"]))
    days = []
    for r in rows:
        row = {**dict(r), "day": r["day"].isoformat()}
        # so the chart can mark where the tariff changed
        row["tariff_label"] = cost_history_service.label_for_day(periods, r["day"])
        days.append(row)
    return {"site_id": str(site["id"]), "from": start.isoformat(), "to": end.isoformat(),
            "days": days}
