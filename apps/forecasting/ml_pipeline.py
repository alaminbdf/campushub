from __future__ import annotations

from datetime import date, timedelta
import numpy as np
import pandas as pd
from django.db.models import Count
from django.utils import timezone
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error

from apps.accounts.models import SystemPolicy, User, log_audit
from apps.forecasting.models import ForecastPrediction, ForecastRun
from apps.library.models import AttendeeSessionAllocation, LibraryZone

SLOT_LABELS = {
    1: "Slot 1 (09:00-11:00)",
    2: "Slot 2 (11:00-13:00)",
    3: "Slot 3 (14:00-16:00)",
    4: "Slot 4 (16:00-18:00)",
}

MIN_REAL_OPERATIONAL_DAYS = 14


def _add_time_safe_lag_features(df: pd.DataFrame) -> pd.DataFrame:
    """
    Computes strictly past 7-day lag features without any backward/future data leakage.
    """
    df = df.sort_values(["zone_id", "date", "slot_order"]).reset_index(drop=True)
    df["lag_7d_demand"] = (
        df.groupby(["zone_id", "slot_order"])["demand"]
        .transform(lambda s: s.shift(7).fillna(s.expanding().mean().shift(1)).fillna(0.0))
        .astype(float)
    )
    return df


def build_synthetic_history(
    zones: list[LibraryZone], days: int = 60, seed: int = 42, reference_today: date | None = None
) -> pd.DataFrame:
    """
    Generates labeled synthetic aggregate occupancy history (zero PII) when authorized
    historical institutional data is < 14 operational days (FR-ML-01, FR-ML-05, DEC-013).
    """
    rng = np.random.default_rng(seed)
    today = reference_today or timezone.localdate()
    start_date = today - timedelta(days=days)
    rows: list[dict] = []

    for day_idx in range(days):
        curr_date = start_date + timedelta(days=day_idx)
        dow = curr_date.weekday()  # 0=Mon ... 6=Sun
        is_weekend = int(dow in (4, 5))  # Fri/Sat weekend pattern in Bangladesh
        is_peak_week = int((day_idx % 28) >= 21)

        for zone in zones:
            capacity = max(zone.seats.filter(is_active=True).count(), 4)
            for slot_order in SLOT_LABELS:
                base_ratio = 0.72 if slot_order in (2, 3) else 0.48
                if is_weekend:
                    base_ratio *= 0.35
                if is_peak_week:
                    base_ratio = min(0.95, base_ratio + 0.18)

                demand = float(np.clip(rng.normal(capacity * base_ratio, 0.75), 0, capacity))
                rows.append(
                    {
                        "zone_id": zone.id,
                        "capacity": capacity,
                        "date": curr_date,
                        "day_of_week": dow,
                        "slot_order": slot_order,
                        "is_weekend": is_weekend,
                        "is_peak_week": is_peak_week,
                        "demand": round(demand, 2),
                    }
                )

    df = pd.DataFrame(rows)
    return _add_time_safe_lag_features(df)


def build_hybrid_training_dataset(
    zones: list[LibraryZone], *, reference_today: date | None = None
) -> tuple[pd.DataFrame, int, bool]:
    """
    Aggregates anonymized historical AttendeeSessionAllocation counts strictly by
    (zone_id, date, slot_order) — zero student IDs exposed (FR-ML-05).
    - If >= 14 distinct past operational days exist: trains purely on real anonymized history.
    - Otherwise: blends real historical aggregates onto labeled synthetic baseline history.
    """
    today = reference_today or timezone.localdate()
    counted_statuses = [
        AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
        AttendeeSessionAllocation.AllocationStatus.CHECKED_IN,
        AttendeeSessionAllocation.AllocationStatus.NO_SHOW,
        AttendeeSessionAllocation.AllocationStatus.RELEASED,
    ]

    real_qs = (
        AttendeeSessionAllocation.objects.filter(
            session__session_date__lt=today,
            seat__zone__in=zones,
            status__in=counted_statuses,
        )
        .values("seat__zone_id", "session__session_date", "session__slot_order")
        .annotate(demand=Count("id"))
    )

    real_map: dict[tuple[int, date, int], float] = {}
    real_dates: set[date] = set()
    for row in real_qs:
        d = row["session__session_date"]
        real_dates.add(d)
        real_map[(row["seat__zone_id"], d, row["session__slot_order"])] = float(row["demand"])

    real_days_used = len(real_dates)
    zone_cap = {z.id: max(z.seats.filter(is_active=True).count(), 4) for z in zones}

    if real_days_used >= MIN_REAL_OPERATIONAL_DAYS:
        sorted_dates = sorted(real_dates)
        rows = []
        for idx, curr_date in enumerate(sorted_dates):
            dow = curr_date.weekday()
            is_weekend = int(dow in (4, 5))
            is_peak_week = int((idx % 28) >= 21)
            for z in zones:
                cap = zone_cap[z.id]
                for slot_order in SLOT_LABELS:
                    val = min(real_map.get((z.id, curr_date, slot_order), 0.0), float(cap))
                    rows.append(
                        {
                            "zone_id": z.id,
                            "capacity": cap,
                            "date": curr_date,
                            "day_of_week": dow,
                            "slot_order": slot_order,
                            "is_weekend": is_weekend,
                            "is_peak_week": is_peak_week,
                            "demand": round(val, 2),
                        }
                    )
        return _add_time_safe_lag_features(pd.DataFrame(rows)), real_days_used, False

    # Fallback / hybrid blend (< 14 real operational days)
    synth_df = build_synthetic_history(zones=zones, days=60, reference_today=today)
    if real_days_used > 0:
        synth_df = synth_df.drop(columns=["lag_7d_demand"])
        for idx, row in synth_df.iterrows():
            key = (int(row["zone_id"]), row["date"], int(row["slot_order"]))
            if key in real_map:
                synth_df.at[idx, "demand"] = min(real_map[key], float(row["capacity"]))
        synth_df = _add_time_safe_lag_features(synth_df)

    return synth_df, real_days_used, True


def run_demand_forecast(
    *, actor: User | None = None, horizon_days: int | None = None
) -> ForecastRun:
    """
    Trains & evaluates a time-aware RandomForestRegressor demand model against a naive
    weekday-slot baseline with strict chronological 80/20 split (FR-ML-02..05).
    """
    zones = list(LibraryZone.objects.all().order_by("id"))
    if not zones:
        raise ValueError("Create at least one LibraryZone before running forecasting.")

    if horizon_days is None:
        try:
            horizon_days = SystemPolicy.get_active().forecast_horizon_days
        except Exception:
            horizon_days = 3

    today = timezone.localdate()
    df, real_days_used, is_synthetic = build_hybrid_training_dataset(
        zones=zones, reference_today=today
    )

    unique_dates = sorted(df["date"].unique())
    split_idx = max(1, min(len(unique_dates) - 1, int(len(unique_dates) * 0.8)))
    split_date = unique_dates[split_idx]

    train_df = df[df["date"] < split_date].copy()
    test_df = df[df["date"] >= split_date].copy()

    baseline_map = (
        train_df.groupby(["zone_id", "day_of_week", "slot_order"])["demand"].mean().to_dict()
    )
    global_mean = float(train_df["demand"].mean())
    baseline_preds = [
        baseline_map.get((r.zone_id, r.day_of_week, r.slot_order), global_mean)
        for r in test_df.itertuples(index=False)
    ]
    baseline_mae = float(mean_absolute_error(test_df["demand"], baseline_preds))

    feature_cols = [
        "zone_id",
        "capacity",
        "day_of_week",
        "slot_order",
        "is_weekend",
        "is_peak_week",
        "lag_7d_demand",
    ]
    model = RandomForestRegressor(n_estimators=120, max_depth=8, random_state=42)
    model.fit(train_df[feature_cols], train_df["demand"])

    test_preds = model.predict(test_df[feature_cols])
    model_mae = float(mean_absolute_error(test_df["demand"], test_preds))
    model_rmse = float(np.sqrt(mean_squared_error(test_df["demand"], test_preds)))

    # Retrain on full chronological window before generating future horizon estimates
    model.fit(df[feature_cols], df["demand"])

    if not is_synthetic:
        version = "rf-demand-v1.1-operational"
        caveat = (
            f"ESTIMATE ONLY — NOT GUARANTEED LIVE SEAT AVAILABILITY. "
            f"Trained on {real_days_used} days of anonymized aggregate CampusHub booking history (zero PII)."
        )
    elif real_days_used > 0:
        version = "rf-demand-v1.1-hybrid"
        caveat = (
            f"ESTIMATE ONLY — NOT GUARANTEED LIVE SEAT AVAILABILITY. "
            f"Hybrid training set blending {real_days_used} anonymized operational day(s) with labeled "
            f"synthetic baseline data (<{MIN_REAL_OPERATIONAL_DAYS} real days threshold)."
        )
    else:
        version = "rf-demand-v1.1-synthetic"
        caveat = (
            "ESTIMATE ONLY — NOT GUARANTEED LIVE SEAT AVAILABILITY. "
            "Trained on clearly labeled synthetic prototype data pending authorized DIU history."
        )

    run = ForecastRun.objects.create(
        model_version=version,
        algorithm="RandomForestRegressor (time-aware 80/20 holdout vs. weekday-slot mean baseline)",
        horizon_days=horizon_days,
        real_days_used=real_days_used,
        is_synthetic_data=is_synthetic,
        baseline_mae=round(baseline_mae, 3),
        model_mae=round(model_mae, 3),
        model_rmse=round(model_rmse, 3),
        caveat_notice=caveat,
    )

    future_rows: list[ForecastPrediction] = []
    for offset in range(horizon_days):
        target_date = today + timedelta(days=offset)
        dow = target_date.weekday()
        is_weekend = int(dow in (4, 5))

        for zone in zones:
            capacity = max(zone.seats.filter(is_active=True).count(), 4)
            for slot_order, slot_label in SLOT_LABELS.items():
                recent_vals = df[
                    (df["zone_id"] == zone.id) & (df["slot_order"] == slot_order)
                ]["demand"]
                lag_val = (
                    float(recent_vals.iloc[-7])
                    if len(recent_vals) >= 7
                    else float(recent_vals.mean())
                )
                X_future = pd.DataFrame(
                    [
                        {
                            "zone_id": zone.id,
                            "capacity": capacity,
                            "day_of_week": dow,
                            "slot_order": slot_order,
                            "is_weekend": is_weekend,
                            "is_peak_week": 0,
                            "lag_7d_demand": lag_val,
                        }
                    ]
                )
                pred = float(np.clip(model.predict(X_future)[0], 0, capacity))
                future_rows.append(
                    ForecastPrediction(
                        run=run,
                        zone=zone,
                        target_date=target_date,
                        slot_order=slot_order,
                        slot_label=slot_label,
                        predicted_demand=round(pred, 2),
                        configured_capacity=capacity,
                    )
                )

    ForecastPrediction.objects.bulk_create(future_rows)
    log_audit(
        actor=actor,
        module="forecasting",
        action="FORECAST_GENERATED",
        target_type="ForecastRun",
        target_id=run.id,
        metadata={
            "model_version": run.model_version,
            "real_days_used": run.real_days_used,
            "is_synthetic_data": run.is_synthetic_data,
            "baseline_mae": run.baseline_mae,
            "model_mae": run.model_mae,
            "model_rmse": run.model_rmse,
        },
    )
    return run
