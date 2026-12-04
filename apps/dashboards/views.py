from __future__ import annotations

import csv
import json
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone

from apps.accounts.models import (
    AuditEvent,
    OperationalRole,
    TechnicalIncident,
    User,
    log_audit,
)
from apps.facilities.models import FacilityTicket
from apps.forecasting.models import ForecastPrediction, ForecastRun
from apps.library.models import (
    AttendeeSessionAllocation,
    LibrarySeat,
    LibrarySession,
    LibraryZone,
    Reservation,
    SeatClosure,
)
from apps.library.services import expire_stale_group_invites
from apps.lost_found.models import LostFoundReport, OwnershipClaim


def _avg_resolution_hours(qs) -> float:
    resolved = list(
        qs.filter(status__in=[FacilityTicket.Status.RESOLVED, FacilityTicket.Status.CLOSED]).values_list(
            "created_at", "updated_at"
        )
    )
    if not resolved:
        return 0.0
    durations = [
        max((upd - crt).total_seconds() / 3600.0, 0.0) for crt, upd in resolved if upd and crt
    ]
    return round(sum(durations) / len(durations), 1) if durations else 0.0


@login_required
def home_view(request: HttpRequest) -> HttpResponse:
    expire_stale_group_invites()
    user = request.user
    today = timezone.localdate()

    kpi_cards: list[dict] = []
    recent_audit = []
    csv_exports: list[dict] = []
    chart_config = None
    extra_context: dict = {}

    active_seats_count = LibrarySeat.objects.filter(is_active=True).count()
    today_sessions_count = max(
        LibrarySession.objects.filter(session_date=today, is_closed=False).count(), 1
    )
    today_slot_capacity = max(active_seats_count * today_sessions_count, 1)
    today_active_allocs = AttendeeSessionAllocation.objects.filter(
        session__session_date=today,
        status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
    ).count()
    today_occupancy_pct = round((today_active_allocs / today_slot_capacity) * 100, 1)

    latest_forecast = (
        ForecastRun.objects.first()
        if user.role
        in {
            OperationalRole.STUDENT,
            OperationalRole.LIBRARY_STAFF,
            OperationalRole.LIBRARY_SUPERVISOR,
            OperationalRole.MANAGEMENT_OFFICER,
            OperationalRole.IT_STAFF,
            OperationalRole.SYSTEM_ADMIN,
        }
        else None
    )

    if user.role == OperationalRole.STUDENT:
        pending_invites = list(
            Reservation.objects.select_related("creator")
            .prefetch_related("allocations__seat", "allocations__session")
            .filter(
                status=Reservation.Status.PENDING_CONSENT,
                allocations__attendee=user,
                allocations__consent_status=AttendeeSessionAllocation.ConsentStatus.PENDING,
            )
            .distinct()[:5]
        )
        upcoming_allocs = list(
            AttendeeSessionAllocation.objects.select_related("seat__zone", "session")
            .filter(
                attendee=user,
                session__session_date__gte=today,
                status__in=AttendeeSessionAllocation.ACTIVE_STATUSES,
            )
            .order_by("session__session_date", "session__slot_order")[:6]
        )
        lf_attention = list(
            LostFoundReport.objects.filter(
                reporter=user, status=LostFoundReport.Status.NEEDS_INFO
            )[:5]
        )
        claim_attention = list(
            OwnershipClaim.objects.select_related("found_report").filter(
                claimant=user, status=OwnershipClaim.ClaimStatus.NEEDS_EVIDENCE
            )[:5]
        )
        ticket_attention = list(
            FacilityTicket.objects.filter(
                reporter=user,
                status__in=[FacilityTicket.Status.NEEDS_INFO, FacilityTicket.Status.RESOLVED],
            )[:5]
        )

        kpi_cards = [
            {
                "label": "My Active Seat Allocations",
                "value": len(upcoming_allocs),
                "sub": "Confirmed / checked-in slots",
                "icon": "bi-journal-bookmark-fill",
            },
            {
                "label": "Pending Group Invites",
                "value": len(pending_invites),
                "sub": "Require your consent before expiry",
                "icon": "bi-people-fill",
            },
            {
                "label": "My Lost & Found Cases",
                "value": LostFoundReport.objects.filter(reporter=user).count()
                + OwnershipClaim.objects.filter(claimant=user).count(),
                "sub": f"{len(lf_attention) + len(claim_attention)} needing clarification/proof",
                "icon": "bi-search-heart",
            },
            {
                "label": "My Facility Tickets",
                "value": FacilityTicket.objects.filter(reporter=user).count(),
                "sub": f"{len(ticket_attention)} awaiting reply or verification",
                "icon": "bi-tools",
            },
        ]
        extra_context.update(
            {
                "student_pending_invites": pending_invites,
                "student_upcoming_allocs": upcoming_allocs,
                "student_lf_attention": lf_attention,
                "student_claim_attention": claim_attention,
                "student_ticket_attention": ticket_attention,
            }
        )

    elif user.role in {OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR}:
        pending_checkins = AttendeeSessionAllocation.objects.filter(
            session__session_date=today,
            status=AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
        ).count()
        checked_in_today = AttendeeSessionAllocation.objects.filter(
            session__session_date=today,
            status=AttendeeSessionAllocation.AllocationStatus.CHECKED_IN,
        ).count()
        noshows_released = AttendeeSessionAllocation.objects.filter(
            session__session_date=today,
            status__in=[
                AttendeeSessionAllocation.AllocationStatus.NO_SHOW,
                AttendeeSessionAllocation.AllocationStatus.RELEASED,
            ],
        ).count()
        active_closures = (
            SeatClosure.objects.filter(session__session_date=today).count()
            + LibraryZone.objects.filter(is_closed=True).count()
        )

        kpi_cards = [
            {
                "label": "Today's Slot Occupancy",
                "value": f"{today_occupancy_pct}%",
                "sub": f"{today_active_allocs} / {today_slot_capacity} seat-slots held",
                "icon": "bi-pie-chart-fill",
            },
            {
                "label": "Pending Check-Ins Today",
                "value": pending_checkins,
                "sub": f"{checked_in_today} already checked in",
                "icon": "bi-qr-code-scan",
            },
            {
                "label": "No-Shows Released Today",
                "value": noshows_released,
                "sub": "Grace-expired capacity reclaimed",
                "icon": "bi-arrow-repeat",
            },
            {
                "label": "Active Closures",
                "value": active_closures,
                "sub": "Seat / zone closures in effect",
                "icon": "bi-slash-circle",
            },
        ]
        if user.role == OperationalRole.LIBRARY_SUPERVISOR:
            overrides_count = Reservation.objects.filter(override_by__isnull=False).count()
            kpi_cards.append(
                {
                    "label": "Audited Supervisor Overrides",
                    "value": overrides_count,
                    "sub": "Authorized quota exceptions",
                    "icon": "bi-shield-check",
                }
            )
            recent_audit = list(
                AuditEvent.objects.select_related("actor").filter(module="library")[:12]
            )
            csv_exports = [
                {
                    "label": "Export Library Utilization & Forecasts (CSV)",
                    "kind": "library-utilization",
                },
                {
                    "label": "Export Library Audit Log (CSV)",
                    "kind": "audit-logs",
                },
            ]

        extra_context["lib_roster_today"] = list(
            AttendeeSessionAllocation.objects.select_related("seat__zone", "session", "attendee")
            .filter(
                session__session_date=today,
                status__in=[
                    AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
                    AttendeeSessionAllocation.AllocationStatus.CHECKED_IN,
                ],
            )
            .order_by("session__slot_order", "seat__seat_code")[:10]
        )

    elif user.role == OperationalRole.LF_REVIEWER:
        pending_screenings = LostFoundReport.objects.filter(
            status=LostFoundReport.Status.SUBMITTED
        ).count()
        awaiting_info = LostFoundReport.objects.filter(
            status=LostFoundReport.Status.NEEDS_INFO
        ).count()
        pending_claims = OwnershipClaim.objects.filter(
            status=OwnershipClaim.ClaimStatus.PENDING
        ).count()
        verified_awaiting_handover = OwnershipClaim.objects.filter(
            status=OwnershipClaim.ClaimStatus.VERIFIED
        ).count()
        completed_handovers = OwnershipClaim.objects.filter(
            status=OwnershipClaim.ClaimStatus.HANDED_OVER
        ).count()

        kpi_cards = [
            {
                "label": "Pending Report Screenings",
                "value": pending_screenings,
                "sub": f"{awaiting_info} awaiting student clarification",
                "icon": "bi-funnel-fill",
            },
            {
                "label": "Pending Ownership Claims",
                "value": pending_claims,
                "sub": "Require secret-mark verification",
                "icon": "bi-patch-question-fill",
            },
            {
                "label": "Awaiting Desk Handover",
                "value": verified_awaiting_handover,
                "sub": "Verified claims ready for release",
                "icon": "bi-box-seam-fill",
            },
            {
                "label": "Completed Handovers",
                "value": completed_handovers,
                "sub": "Chain-of-custody closed",
                "icon": "bi-check2-circle",
            },
        ]
        extra_context["lf_reviewer_queue"] = list(
            LostFoundReport.objects.select_related("reporter").filter(
                status__in=[LostFoundReport.Status.SUBMITTED, LostFoundReport.Status.NEEDS_INFO]
            )[:8]
        )
        extra_context["lf_claims_queue"] = list(
            OwnershipClaim.objects.select_related("found_report", "claimant").filter(
                status__in=[
                    OwnershipClaim.ClaimStatus.PENDING,
                    OwnershipClaim.ClaimStatus.VERIFIED,
                ]
            )[:8]
        )

    elif user.role == OperationalRole.SECURITY_OFFICER:
        assigned_qs = OwnershipClaim.objects.select_related("found_report", "claimant").filter(
            assigned_security_officer=user
        )
        kpi_cards = [
            {
                "label": "Assigned Escalated Cases",
                "value": assigned_qs.filter(status=OwnershipClaim.ClaimStatus.ESCALATED).count(),
                "sub": "Disputed claims assigned strictly to you",
                "icon": "bi-shield-exclamation",
            },
            {
                "label": "Verified Awaiting Handover",
                "value": assigned_qs.filter(status=OwnershipClaim.ClaimStatus.VERIFIED).count(),
                "sub": "Ready for security-assisted handover",
                "icon": "bi-person-check-fill",
            },
            {
                "label": "Completed Security Cases",
                "value": assigned_qs.filter(status=OwnershipClaim.ClaimStatus.HANDED_OVER).count(),
                "sub": "Closed with verified handover",
                "icon": "bi-lock-fill",
            },
        ]
        extra_context["sec_assigned_claims"] = list(assigned_qs[:10])

    elif user.role in {OperationalRole.IT_STAFF, OperationalRole.UTILITY_STAFF}:
        domain_type = (
            FacilityTicket.IssueType.EQUIPMENT
            if user.role == OperationalRole.IT_STAFF
            else FacilityTicket.IssueType.FACILITY
        )
        domain_qs = FacilityTicket.objects.filter(issue_type=domain_type)
        open_statuses = [
            FacilityTicket.Status.SUBMITTED,
            FacilityTicket.Status.UNDER_REVIEW,
            FacilityTicket.Status.NEEDS_INFO,
            FacilityTicket.Status.ASSIGNED,
            FacilityTicket.Status.IN_PROGRESS,
            FacilityTicket.Status.ESCALATED,
            FacilityTicket.Status.REOPENED,
        ]
        my_open = domain_qs.filter(assigned_to=user, status__in=open_statuses).count()
        unassigned_open = domain_qs.filter(
            assigned_to__isnull=True, status__in=open_statuses
        ).count()
        awaiting_info = domain_qs.filter(status=FacilityTicket.Status.NEEDS_INFO).count()
        avg_hrs = _avg_resolution_hours(domain_qs)

        kpi_cards = [
            {
                "label": "My Assigned Open Tickets",
                "value": my_open,
                "sub": f"{domain_type.title()} queue",
                "icon": "bi-person-workspace",
            },
            {
                "label": "Unassigned Queue Triage",
                "value": unassigned_open,
                "sub": "Available to claim in your domain",
                "icon": "bi-inbox-fill",
            },
            {
                "label": "Awaiting Student Clarification",
                "value": awaiting_info,
                "sub": "Paused in NEEDS_INFO",
                "icon": "bi-chat-dots-fill",
            },
            {
                "label": "Avg Resolution Time",
                "value": f"{avg_hrs}h",
                "sub": f"Reopened in queue: {domain_qs.filter(reopen_count__gt=0).count()}",
                "icon": "bi-stopwatch-fill",
            },
        ]
        if user.role == OperationalRole.IT_STAFF:
            open_inc = TechnicalIncident.objects.exclude(
                status=TechnicalIncident.Status.RESOLVED
            ).count()
            kpi_cards.append(
                {
                    "label": "Open Technical Incidents",
                    "value": open_inc,
                    "sub": "OPS-01 health & incident console",
                    "icon": "bi-heart-pulse-fill",
                }
            )
            recent_audit = list(
                AuditEvent.objects.select_related("actor").filter(
                    module__in=["facilities", "accounts", "forecasting"]
                )[:10]
            )

        extra_context["staff_ticket_queue"] = list(
            domain_qs.select_related("reporter", "assigned_to")
            .filter(Q(assigned_to=user) | Q(assigned_to__isnull=True), status__in=open_statuses)[:10]
        )

    elif user.role == OperationalRole.MANAGEMENT_OFFICER:
        total_found = LostFoundReport.objects.filter(
            report_type=LostFoundReport.ReportType.FOUND
        ).count()
        returned_found = LostFoundReport.objects.filter(
            report_type=LostFoundReport.ReportType.FOUND,
            status=LostFoundReport.Status.CLOSED_RETURNED,
        ).count()
        lf_recovery_pct = (
            round((returned_found / total_found) * 100, 1) if total_found else 0.0
        )

        all_tickets = FacilityTicket.objects.all()
        open_tickets = all_tickets.exclude(
            status__in=[FacilityTicket.Status.RESOLVED, FacilityTicket.Status.CLOSED]
        ).count()
        avg_res_hrs = _avg_resolution_hours(all_tickets)

        kpi_cards = [
            {
                "label": "Today's Library Utilization",
                "value": f"{today_occupancy_pct}%",
                "sub": f"{active_seats_count} active seats across zones",
                "icon": "bi-building-check",
            },
            {
                "label": "L&F Verified Recovery Rate",
                "value": f"{lf_recovery_pct}%",
                "sub": f"{returned_found} of {total_found} found items returned",
                "icon": "bi-box2-heart-fill",
            },
            {
                "label": "Open Facility / IT Tickets",
                "value": open_tickets,
                "sub": f"{all_tickets.filter(reopen_count__gt=0).count()} recurring/reopened",
                "icon": "bi-tools",
            },
            {
                "label": "Avg Ticket Resolution",
                "value": f"{avg_res_hrs}h",
                "sub": "Aggregate cross-campus SLA",
                "icon": "bi-speedometer2",
            },
        ]

        # Recurring fault locations (aggregate only — zero student PII)
        hotspots = list(
            FacilityTicket.objects.values("location", "category", "issue_type")
            .annotate(total=Count("id"))
            .order_by("-total", "location")[:6]
        )
        extra_context["mgmt_fault_hotspots"] = hotspots

        # Zone utilization vs ML forecast chart
        zones = list(LibraryZone.objects.all().order_by("id"))
        z_labels = [z.name for z in zones]
        z_live = [
            AttendeeSessionAllocation.objects.filter(
                seat__zone=z,
                session__session_date=today,
                status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
            ).count()
            for z in zones
        ]
        z_pred = []
        for z in zones:
            if latest_forecast:
                preds = latest_forecast.predictions.filter(zone=z, target_date=today)
                z_pred.append(round(sum(p.predicted_demand for p in preds), 1))
            else:
                z_pred.append(0)

        chart_config = {
            "labels": z_labels,
            "live": z_live,
            "predicted": z_pred,
        }
        csv_exports = [
            {
                "label": "Export Executive Campus KPIs (CSV)",
                "kind": "campus-kpis",
            },
            {
                "label": "Export Library Utilization & Forecasts (CSV)",
                "kind": "library-utilization",
            },
        ]

    else:  # OperationalRole.SYSTEM_ADMIN
        active_users = User.objects.filter(is_active=True).count()
        unverified_users = User.objects.filter(email_verified=False).count()
        open_incidents = TechnicalIncident.objects.exclude(
            status=TechnicalIncident.Status.RESOLVED
        ).count()
        total_audits = AuditEvent.objects.count()

        kpi_cards = [
            {
                "label": "Active Registered Accounts",
                "value": active_users,
                "sub": f"{unverified_users} unverified email(s)",
                "icon": "bi-people-fill",
            },
            {
                "label": "Today's Library Utilization",
                "value": f"{today_occupancy_pct}%",
                "sub": f"{active_seats_count} seats configured",
                "icon": "bi-building",
            },
            {
                "label": "Open Technical Incidents",
                "value": open_incidents,
                "sub": "OPS-01 operational status",
                "icon": "bi-heart-pulse-fill",
            },
            {
                "label": "Immutable Audit Records",
                "value": total_audits,
                "sub": "Append-only governance log",
                "icon": "bi-shield-lock-fill",
            },
        ]
        role_breakdown = [
            {
                "role_label": label,
                "count": User.objects.filter(role=code, is_active=True).count(),
            }
            for code, label in OperationalRole.choices
        ]
        extra_context["admin_role_breakdown"] = role_breakdown
        recent_audit = list(AuditEvent.objects.select_related("actor")[:15])
        csv_exports = [
            {"label": "Export Immutable Audit Logs (CSV)", "kind": "audit-logs"},
            {"label": "Export Executive Campus KPIs (CSV)", "kind": "campus-kpis"},
            {
                "label": "Export Library Utilization & Forecasts (CSV)",
                "kind": "library-utilization",
            },
        ]

    # Backward-compatible stats dict alongside richer kpi_cards
    stats = {card["label"]: card["value"] for card in kpi_cards}

    # Dynamic Role-Scoped ML Forecast Widget Data
    ml_widget_json = ""
    ml_best_slot = None
    ml_peak_slot = None
    ml_zone_options = []
    if latest_forecast:
        all_preds = list(
            ForecastPrediction.objects.filter(run=latest_forecast)
            .select_related("zone")
            .order_by("target_date", "slot_order")
        )
        today_preds = [p for p in all_preds if p.target_date == today]
        if not today_preds and all_preds:
            first_dt = all_preds[0].target_date
            today_preds = [p for p in all_preds if p.target_date == first_dt]
        if today_preds:
            sorted_by_crowd = sorted(today_preds, key=lambda p: p.predicted_demand)
            ml_best_slot = sorted_by_crowd[0]
            ml_peak_slot = sorted_by_crowd[-1]
            # Group by zone for interactive chart switching
            by_zone = {}
            for p in today_preds:
                zname = p.zone.name
                ratio = (p.predicted_demand / p.configured_capacity) if p.configured_capacity else 0
                level = "High" if ratio >= 0.75 else ("Moderate" if ratio >= 0.45 else "Low")
                by_zone.setdefault(zname, []).append(
                    {
                        "slot": f"Slot {p.slot_order}",
                        "predicted": round(p.predicted_demand, 2),
                        "level": level,
                    }
                )
            ml_zone_options = list(by_zone.keys())
            ml_widget_json = json.dumps(
                {
                    "date": str(today_preds[0].target_date),
                    "zones": by_zone,
                }
            )

    context = {
        "stats": stats,
        "kpi_cards": kpi_cards,
        "latest_forecast": latest_forecast,
        "ml_widget_json": ml_widget_json,
        "ml_best_slot": ml_best_slot,
        "ml_peak_slot": ml_peak_slot,
        "ml_zone_options": ml_zone_options,
        "recent_audit": recent_audit,
        "csv_exports": csv_exports,
        "chart_config_json": json.dumps(chart_config) if chart_config else "",
        **extra_context,
    }
    return render(request, "dashboards/home.html", context)


@login_required
def export_csv_view(request: HttpRequest, report_kind: str) -> HttpResponse:
    """
    Permission-checked, AuditEvent-logged CSV Export endpoint (FR-SH-04, ADM-03).
    Zero unnecessary personal student data is exposed in aggregate exports.
    """
    user = request.user

    if report_kind == "library-utilization":
        if user.role not in {
            OperationalRole.LIBRARY_SUPERVISOR,
            OperationalRole.MANAGEMENT_OFFICER,
            OperationalRole.SYSTEM_ADMIN,
        }:
            raise PermissionDenied("Not authorized to export library utilization CSV.")

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="library_utilization_forecast.csv"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "Date",
                "Slot Order",
                "Session Label",
                "Zone",
                "Configured Capacity",
                "Live Active/Held Seats",
                "ML Predicted Demand (Estimate Only)",
            ]
        )

        latest_fc = ForecastRun.objects.first()
        pred_map = {}
        if latest_fc:
            for p in latest_fc.predictions.all():
                pred_map[(p.zone_id, p.target_date, p.slot_order)] = p.predicted_demand

        zones = list(LibraryZone.objects.all().order_by("id"))
        for sess in LibrarySession.objects.all().order_by("session_date", "slot_order"):
            for z in zones:
                cap = z.seats.filter(is_active=True).count()
                live = AttendeeSessionAllocation.objects.filter(
                    seat__zone=z,
                    session=sess,
                    status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
                ).count()
                pred = pred_map.get((z.id, sess.session_date, sess.slot_order), "N/A")
                writer.writerow(
                    [sess.session_date, sess.slot_order, sess.label, z.name, cap, live, pred]
                )

    elif report_kind == "campus-kpis":
        if user.role not in {
            OperationalRole.MANAGEMENT_OFFICER,
            OperationalRole.SYSTEM_ADMIN,
        }:
            raise PermissionDenied("Not authorized to export executive campus KPIs CSV.")

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="campus_executive_kpis.csv"'
        writer = csv.writer(response)
        writer.writerow(["Module", "Metric", "Value"])
        writer.writerow(
            ["Library", "Active Seats", LibrarySeat.objects.filter(is_active=True).count()]
        )
        writer.writerow(
            [
                "Library",
                "Confirmed Reservations",
                Reservation.objects.filter(status=Reservation.Status.CONFIRMED).count(),
            ]
        )
        writer.writerow(
            [
                "Lost & Found",
                "Active Reports",
                LostFoundReport.objects.filter(status=LostFoundReport.Status.ACTIVE).count(),
            ]
        )
        writer.writerow(
            [
                "Lost & Found",
                "Closed Returned Cases",
                LostFoundReport.objects.filter(
                    status=LostFoundReport.Status.CLOSED_RETURNED
                ).count(),
            ]
        )
        writer.writerow(
            [
                "Facilities",
                "Open Tickets",
                FacilityTicket.objects.exclude(
                    status__in=[FacilityTicket.Status.RESOLVED, FacilityTicket.Status.CLOSED]
                ).count(),
            ]
        )
        writer.writerow(
            [
                "Facilities",
                "Avg Resolution Hours",
                _avg_resolution_hours(FacilityTicket.objects.all()),
            ]
        )
        for hs in (
            FacilityTicket.objects.values("location", "category")
            .annotate(total=Count("id"))
            .order_by("-total")[:10]
        ):
            writer.writerow(
                [
                    "Facility Hotspot",
                    f"{hs['category']} @ {hs['location']}",
                    hs["total"],
                ]
            )

    elif report_kind == "audit-logs":
        if user.role not in {
            OperationalRole.SYSTEM_ADMIN,
            OperationalRole.LIBRARY_SUPERVISOR,
        }:
            raise PermissionDenied("Not authorized to export audit logs CSV.")

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="campushub_audit_logs.csv"'
        writer = csv.writer(response)
        writer.writerow(["Timestamp", "Actor ID", "Module", "Action", "Target Type", "Target ID", "Reason"])

        qs = AuditEvent.objects.select_related("actor")
        if user.role == OperationalRole.LIBRARY_SUPERVISOR:
            qs = qs.filter(module="library")

        for ev in qs[:500]:
            writer.writerow(
                [
                    ev.created_at.isoformat(),
                    ev.actor.institutional_id if ev.actor else "SYSTEM",
                    ev.module,
                    ev.action,
                    ev.target_type,
                    ev.target_id,
                    ev.reason,
                ]
            )
    else:
        raise PermissionDenied("Unknown or unauthorized CSV report kind.")

    log_audit(
        actor=user,
        module="dashboards",
        action="CSV_REPORT_EXPORTED",
        target_type="CSVReport",
        target_id=report_kind,
        reason=f"Authorized {user.role} CSV export",
        metadata={"report_kind": report_kind},
    )
    return response


def health_view(request: HttpRequest) -> JsonResponse:
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    return JsonResponse({"status": "ok", "service": "CampusHub Prototype"})
