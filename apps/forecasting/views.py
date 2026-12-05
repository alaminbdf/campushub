from __future__ import annotations

import json
from datetime import date
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.models import OperationalRole
from apps.accounts.permissions import role_required
from apps.forecasting.ml_pipeline import run_demand_forecast
from apps.forecasting.models import ForecastRun
from apps.library.models import AttendeeSessionAllocation, LibraryZone


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.LIBRARY_STAFF,
    OperationalRole.LIBRARY_SUPERVISOR,
    OperationalRole.MANAGEMENT_OFFICER,
    OperationalRole.IT_STAFF,
    OperationalRole.SYSTEM_ADMIN,
)
def index_view(request: HttpRequest) -> HttpResponse:
    latest_run = ForecastRun.objects.prefetch_related("predictions__zone").first()
    zones = list(LibraryZone.objects.all().order_by("floor_no", "name"))

    zone_filter = request.GET.get("zone_id", "").strip()
    date_filter = request.GET.get("date", "").strip()

    rows = []
    labels = []
    predicted_vals = []
    capacity_vals = []
    recommended_slots = []
    available_dates = []

    if latest_run:
        all_preds = list(latest_run.predictions.all())
        available_dates = sorted({p.target_date for p in all_preds})

        filtered_preds = all_preds
        if zone_filter.isdigit():
            filtered_preds = [p for p in filtered_preds if p.zone_id == int(zone_filter)]
        if date_filter:
            try:
                parsed_d = date.fromisoformat(date_filter)
                filtered_preds = [p for p in filtered_preds if p.target_date == parsed_d]
            except ValueError:
                pass

        for pred in filtered_preds[:24]:
            live_booked = AttendeeSessionAllocation.objects.filter(
                seat__zone=pred.zone,
                session__session_date=pred.target_date,
                session__slot_order=pred.slot_order,
                status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
            ).count()
            live_available = max(pred.configured_capacity - live_booked, 0)
            crowd_pct = (
                round((pred.predicted_demand / pred.configured_capacity) * 100)
                if pred.configured_capacity
                else 0
            )
            rows.append(
                {
                    "pred": pred,
                    "live_booked": live_booked,
                    "live_available": live_available,
                    "crowd_pct": crowd_pct,
                }
            )
            labels.append(
                f"{pred.target_date.strftime('%b %d')} S{pred.slot_order} ({pred.zone.name[:10]})"
            )
            predicted_vals.append(pred.predicted_demand)
            capacity_vals.append(pred.configured_capacity)

        recommended_slots = sorted(
            rows,
            key=lambda r: (r["crowd_pct"], r["pred"].target_date, r["pred"].slot_order),
        )[:3]

    # Build Crowd Pulse (A + F): Smart AI Feed + Zone x Session Heatmap Matrix
    heatmap_date = None
    heatmap_slots = []
    heatmap_matrix = []
    best_quiet_slot = None
    peak_rush_slot = None
    if rows:
        sorted_crowd = sorted(rows, key=lambda r: r["crowd_pct"])
        best_quiet_slot = sorted_crowd[0]
        peak_rush_slot = sorted_crowd[-1]

        # Pick active date for the heatmap matrix (selected date filter or first date in rows)
        heatmap_date = rows[0]["pred"].target_date
        day_rows = [r for r in rows if r["pred"].target_date == heatmap_date]

        slot_map = {}
        zone_map = {}
        for r in day_rows:
            so = r["pred"].slot_order
            slot_map[so] = r["pred"].slot_label
            zname = r["pred"].zone.name
            pct = r["crowd_pct"]
            level = "busy" if pct >= 75 else ("moderate" if pct >= 55 else "quiet")
            level_label = "Busy" if level == "busy" else ("Moderate" if level == "moderate" else "Quiet")
            zone_map.setdefault(zname, {})[so] = {
                "pct": pct,
                "level": level,
                "level_label": level_label,
                "live_available": r["live_available"],
                "capacity": r["pred"].configured_capacity,
                "date_str": r["pred"].target_date.strftime("%Y-%m-%d"),
            }
        heatmap_slots = [{"order": k, "label": slot_map[k]} for k in sorted(slot_map.keys())]
        for zname, cells_by_slot in zone_map.items():
            heatmap_matrix.append(
                {
                    "zone_name": zname,
                    "cells": [cells_by_slot.get(s["order"]) for s in heatmap_slots],
                }
            )

    can_trigger = request.user.role in {
        OperationalRole.LIBRARY_SUPERVISOR,
        OperationalRole.MANAGEMENT_OFFICER,
        OperationalRole.IT_STAFF,
        OperationalRole.SYSTEM_ADMIN,
    }
    context = {
        "latest_run": latest_run,
        "zones": zones,
        "available_dates": available_dates,
        "zone_filter": zone_filter,
        "date_filter": date_filter,
        "rows": rows,
        "recommended_slots": recommended_slots,
        "heatmap_date": heatmap_date,
        "heatmap_slots": heatmap_slots,
        "heatmap_matrix": heatmap_matrix,
        "best_quiet_slot": best_quiet_slot,
        "peak_rush_slot": peak_rush_slot,
        "can_trigger": can_trigger,
        "chart_labels_json": json.dumps(labels),
        "chart_predicted_json": json.dumps(predicted_vals),
        "chart_capacity_json": json.dumps(capacity_vals),
    }
    return render(request, "forecasting/index.html", context)


@require_POST
@role_required(
    OperationalRole.LIBRARY_SUPERVISOR,
    OperationalRole.MANAGEMENT_OFFICER,
    OperationalRole.IT_STAFF,
    OperationalRole.SYSTEM_ADMIN,
)
def generate_forecast_view(request: HttpRequest) -> HttpResponse:
    run = run_demand_forecast(actor=request.user)
    messages.success(
        request,
        f"Forecast updated ({run.model_version}) — Model MAE: {run.model_mae} vs Baseline MAE: {run.baseline_mae} "
        f"(Real days blended: {run.real_days_used}).",
    )
    return redirect("forecasting:index")
