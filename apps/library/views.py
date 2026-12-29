from __future__ import annotations

from datetime import date, time, timedelta
import re
import uuid
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.models import OperationalRole, User
from apps.accounts.permissions import role_required
from apps.library.models import (
    AttendeeSessionAllocation,
    BookingPolicy,
    LibrarySeat,
    LibrarySession,
    LibraryZone,
    Reservation,
    SeatClosure,
)
from apps.library.seat_catalog import seat_code_metadata_map
from apps.library.services import (
    AllocationRequestItem,
    cancel_reservation,
    check_in_allocation,
    close_seat_temporarily,
    create_reservation,
    expire_stale_group_invites,
    identify_expired_no_shows,
    modify_reservation,
    release_expired_no_shows,
    reopen_seat_closure,
    respond_to_group_invitation,
    set_allocation_hold_exception,
    set_zone_closure,
)


DEFAULT_DAILY_SESSIONS = [
    (1, "Slot 1 (08:30 AM - 10:30 AM)", time(8, 30), time(10, 30)),
    (2, "Slot 2 (10:30 AM - 12:30 PM)", time(10, 30), time(12, 30)),
    (3, "Slot 3 (12:30 PM - 02:30 PM)", time(12, 30), time(14, 30)),
    (4, "Slot 4 (02:30 PM - 04:30 PM)", time(14, 30), time(16, 30)),
]


def _ensure_sessions_for_date(target_date: date) -> list[LibrarySession]:
    sessions = list(
        LibrarySession.objects.filter(session_date=target_date).order_by("slot_order")
    )
    if not sessions:
        for slot_order, label, start_t, end_t in DEFAULT_DAILY_SESSIONS:
            LibrarySession.objects.get_or_create(
                session_date=target_date,
                slot_order=slot_order,
                defaults={"label": label, "start_time": start_t, "end_time": end_t},
            )
        sessions = list(
            LibrarySession.objects.filter(session_date=target_date).order_by("slot_order")
        )
    return sessions


def _zone_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.LIBRARY_STAFF,
    OperationalRole.LIBRARY_SUPERVISOR,
    OperationalRole.MANAGEMENT_OFFICER,
    OperationalRole.SYSTEM_ADMIN,
)
def index_view(request: HttpRequest) -> HttpResponse:
    expire_stale_group_invites()

    date_str = request.GET.get("date")
    today = timezone.localdate()
    max_booking_date = today + timedelta(days=1)
    try:
        selected_date = date.fromisoformat(date_str) if date_str else today
    except ValueError:
        selected_date = today
    if request.user.role == OperationalRole.STUDENT:
        if selected_date < today:
            selected_date = today
        elif selected_date > max_booking_date:
            selected_date = max_booking_date

    sessions = _ensure_sessions_for_date(selected_date)
    seats = list(
        LibrarySeat.objects.select_related("zone")
        .filter(is_active=True)
        .order_by("zone__name", "seat_code")
    )
    zones = list(
        LibraryZone.objects.filter(seats__is_active=True)
        .distinct()
        .order_by("floor_no", "name")
    )
    policy = BookingPolicy.get_active()
    meta_map = seat_code_metadata_map()

    zone_filters = [
        {
            "id": z.id,
            "name": z.name,
            "floor_no": z.floor_no,
            "slug": _zone_slug(z.name),
            "is_closed": z.is_closed,
            "closure_reason": z.closure_reason,
        }
        for z in zones
    ]

    holding_allocs = AttendeeSessionAllocation.objects.filter(
        session__session_date=selected_date,
        status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
    ).values_list("seat_id", "session_id", "status", "attendee_id")

    pair_status_map: dict[tuple[int, int], tuple[str, object]] = {}
    for st_id, sess_id, alloc_st, attendee_id in holding_allocs:
        pair_status_map[(st_id, sess_id)] = (alloc_st, attendee_id)

    closed_pairs = set(
        SeatClosure.objects.filter(session__session_date=selected_date).values_list(
            "seat_id", "session_id"
        )
    )

    current_uid = request.user.id
    availability_rows = []
    seat_payload = []
    for index, seat in enumerate(seats):
        slot_states = []
        session_states: dict[str, str] = {}
        for sess in sessions:
            if seat.zone.is_closed or sess.is_closed or (seat.id, sess.id) in closed_pairs:
                state = "CLOSED"
                js_state = "occupied"
            elif (seat.id, sess.id) in pair_status_map:
                alloc_st, attendee_id = pair_status_map[(seat.id, sess.id)]
                if attendee_id == current_uid:
                    state = "YOURS"
                    js_state = "yours"
                elif alloc_st == AttendeeSessionAllocation.AllocationStatus.PENDING:
                    state = "HELD_PENDING"
                    js_state = "reserved"
                else:
                    state = "BOOKED"
                    js_state = "occupied"
            else:
                state = "AVAILABLE"
                js_state = "available"
            slot_states.append({"session": sess, "state": state})
            session_states[str(sess.id)] = js_state

        availability_rows.append({"seat": seat, "slots": slot_states})

        status = "occupied" if seat.zone.is_closed else "available"
        if session_states:
            vals = set(session_states.values())
            if "yours" in vals:
                status = "yours"
            elif "available" in vals:
                status = "available"
            elif "reserved" in vals:
                status = "reserved"
            else:
                status = "occupied"

        m_info = meta_map.get(seat.seat_code, {})
        seat_payload.append(
            {
                "code": seat.seat_code,
                "id": seat.id,
                "title": f"Seat {seat.seat_code}",
                "sub": seat.zone.name,
                "zone": _zone_slug(seat.zone.name),
                "zoneName": seat.zone.name,
                "hasPower": seat.has_power_outlet,
                "status": status,
                "sessionStates": session_states,
                "glbNode": m_info.get("glbNode"),
                "seatType": m_info.get("seatType", "table_chair"),
                "rawZone": m_info.get("rawZone", ""),
                "pos3d": m_info.get("position"),
                "rotY": m_info.get("rotationY", 0.0),
            }
        )

    timeline_sessions = [
        {
            "id": s.id,
            "slotOrder": s.slot_order,
            "label": s.label,
            "shortTime": s.start_time.strftime("%H:%M"),
            "isClosed": s.is_closed,
        }
        for s in sessions
    ]

    user = request.user
    pending_invites_count = (
        Reservation.objects.filter(
            status=Reservation.Status.PENDING_CONSENT,
            allocations__attendee=user,
            allocations__consent_status=AttendeeSessionAllocation.ConsentStatus.PENDING,
        )
        .distinct()
        .count()
        if user.role == OperationalRole.STUDENT
        else 0
    )

    other_students = (
        User.objects.filter(role=OperationalRole.STUDENT, is_active=True)
        .exclude(id=user.id)
        .order_by("institutional_id")
    )

    all_dates = sorted(
        set(
            LibrarySession.objects.filter(session_date__gte=today).values_list(
                "session_date", flat=True
            )
        )
        | {selected_date}
    )

    context = {
        "selected_date": selected_date,
        "today_date": today,
        "max_booking_date": max_booking_date,
        "available_dates": all_dates,
        "sessions": sessions,
        "seats": seats,
        "zones": zones,
        "zone_filters": zone_filters,
        "policy": policy,
        "availability_rows": availability_rows,
        "seat_payload": seat_payload,
        "timeline_sessions": timeline_sessions,
        "pending_invites_count": pending_invites_count,
        "other_students": other_students,
        "idempotency_token": str(uuid.uuid4()),
    }
    return render(request, "library/index.html", context)


@role_required(OperationalRole.STUDENT)
def my_bookings_view(request: HttpRequest) -> HttpResponse:
    """Dedicated Student sub-page for Group Invitations, Reservations (Modify/Cancel), and Self Check-In."""
    expire_stale_group_invites()
    user = request.user
    today = timezone.localdate()
    policy = BookingPolicy.get_active()
    seats = list(
        LibrarySeat.objects.select_related("zone")
        .filter(is_active=True)
        .order_by("zone__name", "seat_code")
    )

    pending_invites = list(
        Reservation.objects.select_related("creator")
        .filter(
            status=Reservation.Status.PENDING_CONSENT,
            allocations__attendee=user,
            allocations__consent_status=AttendeeSessionAllocation.ConsentStatus.PENDING,
        )
        .distinct()
        .prefetch_related("allocations__seat", "allocations__session", "allocations__attendee")
    )

    my_reservations = list(
        Reservation.objects.select_related("creator")
        .prefetch_related("allocations__seat__zone", "allocations__session", "allocations__attendee")
        .filter(Q(creator=user) | Q(allocations__attendee=user))
        .distinct()
        .order_by("-created_at")[:20]
    )

    res_dates = {r.operational_date for r in my_reservations}
    sessions_map: dict[date, list[LibrarySession]] = {}
    for sess in LibrarySession.objects.filter(session_date__in=res_dates).order_by("slot_order"):
        sessions_map.setdefault(sess.session_date, []).append(sess)
    for r in my_reservations:
        r.date_sessions = sessions_map.get(r.operational_date, [])

    my_allocations = list(
        AttendeeSessionAllocation.objects.select_related(
            "reservation", "seat", "seat__zone", "session", "attendee"
        )
        .filter(Q(attendee=user) | Q(reservation__creator=user))
        .order_by("-session__session_date", "session__slot_order")[:35]
    )

    context = {
        "today_date": today,
        "policy": policy,
        "seats": seats,
        "pending_invites": pending_invites,
        "my_reservations": my_reservations,
        "my_allocations": my_allocations,
    }
    return render(request, "library/my_bookings.html", context)


@role_required(OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR)
def operations_view(request: HttpRequest) -> HttpResponse:
    """Dedicated Staff & Supervisor Operations Console sub-page."""
    expire_stale_group_invites()
    today = timezone.localdate()
    date_str = request.GET.get("date")
    try:
        selected_date = date.fromisoformat(date_str) if date_str else today
    except ValueError:
        selected_date = today

    sessions = _ensure_sessions_for_date(selected_date)
    seats = list(
        LibrarySeat.objects.select_related("zone")
        .filter(is_active=True)
        .order_by("zone__name", "seat_code")
    )
    zones = list(LibraryZone.objects.all().order_by("floor_no", "name"))
    policy = BookingPolicy.get_active()

    filter_zone_id = request.GET.get("zone_id", "").strip()
    filter_session_id = request.GET.get("session_id", "").strip()

    duty_qs = (
        AttendeeSessionAllocation.objects.select_related(
            "reservation", "seat", "seat__zone", "session", "attendee"
        )
        .filter(session__session_date=selected_date)
        .order_by("session__slot_order", "seat__seat_code")
    )
    if filter_zone_id.isdigit():
        duty_qs = duty_qs.filter(seat__zone_id=int(filter_zone_id))
    if filter_session_id.isdigit():
        duty_qs = duty_qs.filter(session_id=int(filter_session_id))

    active_seat_closures = list(
        SeatClosure.objects.select_related("seat__zone", "session", "closed_by").filter(
            session__session_date=selected_date
        )
    )
    all_students = list(
        User.objects.filter(role=OperationalRole.STUDENT, is_active=True).order_by(
            "institutional_id"
        )
    )

    context = {
        "selected_date": selected_date,
        "today_date": today,
        "sessions": sessions,
        "seats": seats,
        "zones": zones,
        "policy": policy,
        "duty_allocations": list(duty_qs),
        "active_seat_closures": active_seat_closures,
        "filter_zone_id": filter_zone_id,
        "filter_session_id": filter_session_id,
        "all_students": all_students,
    }
    return render(request, "library/operations.html", context)


@require_POST
@role_required(OperationalRole.STUDENT)
def book_individual_view(request: HttpRequest) -> HttpResponse:
    op_date = date.fromisoformat(request.POST["operational_date"])
    seat_raw = request.POST.get("seat_id", "").strip()
    if not seat_raw.isdigit():
        messages.error(request, "Please select an available seat on the floorplan.")
        return redirect(f"/library/?date={op_date.isoformat()}")

    seat_id = int(seat_raw)
    session_ids = [int(sid) for sid in request.POST.getlist("session_ids") if sid.isdigit()]
    idem_key = request.POST.get("idempotency_key") or None

    items = [
        AllocationRequestItem(attendee_id=request.user.id, seat_id=seat_id, session_id=sid)
        for sid in session_ids
    ]
    try:
        res = create_reservation(
            creator=request.user,
            operational_date=op_date,
            items=items,
            idempotency_key=idem_key,
        )
        messages.success(request, f"Individual reservation confirmed (ID: {str(res.id)[:8]}).")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))

    return redirect(f"/library/?date={op_date.isoformat()}")


@require_POST
@role_required(OperationalRole.STUDENT)
def book_group_view(request: HttpRequest) -> HttpResponse:
    op_date = date.fromisoformat(request.POST["operational_date"])
    creator_seat_raw = request.POST.get("creator_seat_id", "").strip()
    if not creator_seat_raw.isdigit():
        messages.error(request, "Please select a valid seat for yourself first.")
        return redirect(f"/library/?date={op_date.isoformat()}")

    creator_seat_id = int(creator_seat_raw)
    creator_session_ids = [
        int(sid) for sid in request.POST.getlist("creator_session_ids") if sid.isdigit()
    ]
    if not creator_session_ids:
        messages.error(request, "Select at least one session for yourself.")
        return redirect(f"/library/?date={op_date.isoformat()}")

    items: list[AllocationRequestItem] = [
        AllocationRequestItem(attendee_id=request.user.id, seat_id=creator_seat_id, session_id=sid)
        for sid in creator_session_ids
    ]

    row_indices = request.POST.getlist("invitee_row_indices")
    invited_labels: list[str] = []
    seen_invitees: set[uuid.UUID] = {request.user.id}

    if row_indices:
        if len(row_indices) > 3:
            messages.error(
                request,
                "You can invite at most 3 students (maximum 4 seats total including yourself).",
            )
            return redirect(f"/library/?date={op_date.isoformat()}")
        for idx in row_indices:
            inst_id = request.POST.get(f"invitee_inst_id_{idx}", "").strip()
            seat_raw = request.POST.get(f"invitee_seat_id_{idx}", "").strip()
            sess_ids = [
                int(sid)
                for sid in request.POST.getlist(f"invitee_session_ids_{idx}")
                if sid.isdigit()
            ] or list(creator_session_ids)
            invitee = User.objects.filter(
                institutional_id__iexact=inst_id, role=OperationalRole.STUDENT, is_active=True
            ).first()
            if not invitee or invitee.id in seen_invitees or not seat_raw.isdigit() or not sess_ids:
                messages.error(
                    request,
                    "Every invitee row must specify a unique active student and a seat selected from the 3D map.",
                )
                return redirect(f"/library/?date={op_date.isoformat()}")
            seen_invitees.add(invitee.id)
            invited_labels.append(invitee.institutional_id)
            inv_seat_id = int(seat_raw)
            for sid in sess_ids:
                items.append(
                    AllocationRequestItem(
                        attendee_id=invitee.id, seat_id=inv_seat_id, session_id=sid
                    )
                )
    else:
        # Backward-compatible single-invitee payload
        invitee_inst_id = request.POST.get("invitee_institutional_id", "").strip()
        invitee_seat_raw = request.POST.get("invitee_seat_id", "").strip()
        invitee_session_ids = [
            int(sid) for sid in request.POST.getlist("invitee_session_ids") if sid.isdigit()
        ]
        invitee = User.objects.filter(
            institutional_id__iexact=invitee_inst_id, role=OperationalRole.STUDENT, is_active=True
        ).first()
        if not invitee or invitee.id == request.user.id or not invitee_seat_raw.isdigit() or not invitee_session_ids:
            messages.error(
                request, "Please select a valid different student, seat, and session(s) to invite."
            )
            return redirect(f"/library/?date={op_date.isoformat()}")
        invited_labels.append(invitee.institutional_id)
        inv_seat_id = int(invitee_seat_raw)
        for sid in invitee_session_ids:
            items.append(
                AllocationRequestItem(
                    attendee_id=invitee.id, seat_id=inv_seat_id, session_id=sid
                )
            )

    try:
        res = create_reservation(
            creator=request.user,
            operational_date=op_date,
            items=items,
            idempotency_key=request.POST.get("idempotency_key") or None,
        )
        messages.success(
            request,
            f"Group reservation created (ID: {str(res.id)[:8]}) — status: {res.get_status_display()}. "
            f"Waiting for {', '.join(invited_labels)} to accept before expiry.",
        )
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))

    return redirect(f"/library/?date={op_date.isoformat()}")


@require_POST
@role_required(OperationalRole.STUDENT)
def respond_invite_view(request: HttpRequest, reservation_id: uuid.UUID) -> HttpResponse:
    accept = request.POST.get("decision") == "accept"
    try:
        res = respond_to_group_invitation(
            attendee=request.user, reservation_id=reservation_id, accept=accept
        )
        messages.success(
            request, f"Invitation response saved. Reservation status: {res.get_status_display()}."
        )
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("library:my_bookings")


@require_POST
@role_required(OperationalRole.STUDENT, OperationalRole.LIBRARY_SUPERVISOR)
def modify_reservation_view(request: HttpRequest, reservation_id: uuid.UUID) -> HttpResponse:
    reservation = get_object_or_404(
        Reservation.objects.prefetch_related("allocations"), id=reservation_id
    )
    existing_by_attendee: dict[uuid.UUID, list[AttendeeSessionAllocation]] = {}
    for a in reservation.allocations.all():
        existing_by_attendee.setdefault(a.attendee_id, []).append(a)

    items: list[AllocationRequestItem] = []
    # Support per-attendee form controls (attendee_seat_<uuid>, attendee_sessions_<uuid>)
    # or simple creator seat_id + session_ids payload
    used_per_attendee = False
    for aid in existing_by_attendee:
        seat_key = f"attendee_seat_{aid}"
        sess_key = f"attendee_sessions_{aid}"
        if seat_key in request.POST:
            used_per_attendee = True
            st_id = int(request.POST[seat_key])
            s_ids = [int(x) for x in request.POST.getlist(sess_key) if x.isdigit()]
            for sid in s_ids:
                items.append(AllocationRequestItem(attendee_id=aid, seat_id=st_id, session_id=sid))

    if not used_per_attendee:
        new_seat_id = int(request.POST["seat_id"])
        new_session_ids = [int(x) for x in request.POST.getlist("session_ids") if x.isdigit()]
        for sid in new_session_ids:
            items.append(
                AllocationRequestItem(
                    attendee_id=reservation.creator_id,
                    seat_id=new_seat_id,
                    session_id=sid,
                )
            )
        for aid, prev_allocs in existing_by_attendee.items():
            if aid != reservation.creator_id:
                for pa in prev_allocs:
                    items.append(
                        AllocationRequestItem(
                            attendee_id=aid, seat_id=pa.seat_id, session_id=pa.session_id
                        )
                    )

    try:
        updated = modify_reservation(
            actor=request.user, reservation_id=reservation_id, items=items
        )
        messages.success(
            request,
            f"Reservation {str(updated.id)[:8]} modified ({updated.get_status_display()}).",
        )
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    if request.user.role == OperationalRole.STUDENT:
        return redirect("library:my_bookings")
    return redirect(f"/library/operations/?date={reservation.operational_date.isoformat()}")


@require_POST
@role_required(
    OperationalRole.STUDENT, OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR
)
def cancel_reservation_view(request: HttpRequest, reservation_id: uuid.UUID) -> HttpResponse:
    reason = request.POST.get("reason", "").strip() or "User requested cancellation"
    try:
        res = cancel_reservation(
            actor=request.user,
            reservation_id=reservation_id,
            reason=reason,
        )
        messages.success(request, "Reservation cancelled and history recorded.")
        if request.user.role == OperationalRole.STUDENT:
            return redirect("library:my_bookings")
        return redirect(f"/library/operations/?date={res.operational_date.isoformat()}")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect("library:my_bookings" if request.user.role == OperationalRole.STUDENT else "library:operations")


@require_POST
@role_required(
    OperationalRole.STUDENT, OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR
)
def checkin_view(request: HttpRequest, allocation_id: uuid.UUID) -> HttpResponse:
    try:
        alloc = check_in_allocation(actor=request.user, allocation_id=allocation_id)
        messages.success(request, f"Check-in recorded for Seat {alloc.seat.seat_code}.")
        if request.user.role == OperationalRole.STUDENT:
            return redirect("library:my_bookings")
        return redirect(f"/library/operations/?date={alloc.session.session_date.isoformat()}")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("library:my_bookings" if request.user.role == OperationalRole.STUDENT else "library:operations")


@require_POST
@role_required(OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR)
def identify_noshows_view(request: HttpRequest) -> HttpResponse:
    count = identify_expired_no_shows(actor=request.user)
    messages.info(
        request,
        f"Stage 1 complete: {count} overdue unchecked allocation(s) flagged as NO_SHOW.",
    )
    return redirect("library:operations")


@require_POST
@role_required(OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR)
def release_noshows_view(request: HttpRequest) -> HttpResponse:
    count = release_expired_no_shows(actor=request.user)
    messages.info(
        request,
        f"No-show sweep complete: {count} expired allocation(s) recorded and released.",
    )
    return redirect("library:operations")


@require_POST
@role_required(OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR)
def toggle_hold_exception_view(request: HttpRequest, allocation_id: uuid.UUID) -> HttpResponse:
    hold = request.POST.get("hold") == "1"
    reason = request.POST.get("reason", "").strip()
    try:
        alloc = set_allocation_hold_exception(
            actor=request.user, allocation_id=allocation_id, hold=hold, reason=reason
        )
        state_txt = "placed" if alloc.hold_exception else "cleared"
        messages.success(request, f"No-show hold exception {state_txt} for {alloc.seat.seat_code}.")
        return redirect(f"/library/operations/?date={alloc.session.session_date.isoformat()}")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("library:operations")


@require_POST
@role_required(OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR)
def close_seat_view(request: HttpRequest) -> HttpResponse:
    seat = get_object_or_404(LibrarySeat, id=request.POST["seat_id"])
    session = get_object_or_404(LibrarySession, id=request.POST["session_id"])
    reason = request.POST.get("reason", "").strip() or "Temporary operational maintenance"
    cancel_conflicts = request.POST.get("cancel_conflicts") == "on"
    try:
        close_seat_temporarily(
            actor=request.user,
            seat=seat,
            session=session,
            reason=reason,
            cancel_conflicts=cancel_conflicts,
        )
        messages.warning(request, f"Seat {seat.seat_code} closed for {session.label}.")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect(f"/library/operations/?date={session.session_date.isoformat()}")


@require_POST
@role_required(OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR)
def reopen_seat_view(request: HttpRequest, closure_id: int) -> HttpResponse:
    try:
        seat_code, op_date = reopen_seat_closure(actor=request.user, closure_id=closure_id)
        messages.success(request, f"Seat {seat_code} reopened.")
        return redirect(f"/library/operations/?date={op_date.isoformat()}")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, str(exc))
    return redirect("library:operations")


@require_POST
@role_required(OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR)
def toggle_zone_closure_view(request: HttpRequest) -> HttpResponse:
    zone = get_object_or_404(LibraryZone, id=request.POST["zone_id"])
    close = request.POST.get("action") == "close"
    reason = request.POST.get("reason", "").strip()
    cancel_conflicts = request.POST.get("cancel_conflicts") == "on"
    try:
        set_zone_closure(
            actor=request.user,
            zone=zone,
            close=close,
            reason=reason,
            cancel_conflicts=cancel_conflicts,
        )
        messages.success(
            request,
            f"Zone '{zone.name}' {'closed temporarily' if close else 'reopened'}.",
        )
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("library:operations")


@require_POST
@role_required(OperationalRole.LIBRARY_SUPERVISOR)
def supervisor_override_view(request: HttpRequest) -> HttpResponse:
    op_date = date.fromisoformat(request.POST["operational_date"])
    student = get_object_or_404(
        User,
        id=request.POST["student_id"],
        role=OperationalRole.STUDENT,
        is_active=True,
    )
    seat_id = int(request.POST["seat_id"])
    session_ids = [int(x) for x in request.POST.getlist("session_ids") if x.isdigit()]
    override_reason = request.POST.get("override_reason", "").strip()

    items = [
        AllocationRequestItem(attendee_id=student.id, seat_id=seat_id, session_id=sid)
        for sid in session_ids
    ]
    try:
        res = create_reservation(
            creator=student,
            operational_date=op_date,
            items=items,
            supervisor_override_by=request.user,
            override_reason=override_reason,
        )
        messages.success(
            request,
            f"Supervisor override reservation confirmed for {student.institutional_id} (ID: {str(res.id)[:8]}).",
        )
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect(f"/library/operations/?date={op_date.isoformat()}")
