from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import OperationalRole, User, log_audit, notify_user
from apps.library.models import (
    AttendeeSessionAllocation,
    BookingPolicy,
    LibrarySeat,
    LibrarySession,
    LibraryZone,
    Reservation,
    SeatClosure,
)


@dataclass(frozen=True)
class AllocationRequestItem:
    attendee_id: UUID
    seat_id: int
    session_id: int


MAX_GROUP_INVITEES = 3
MAX_GROUP_ATTENDEES = 4  # 1 host + up to 3 invitees
MAX_SESSIONS_PER_STUDENT_PER_DAY = 2  # Strict cap across both Individual and Group bookings


def _combine_local(session_date: date, session_time) -> datetime:
    naive = datetime.combine(session_date, session_time)
    if timezone.is_naive(naive):
        return timezone.make_aware(naive, timezone.get_current_timezone())
    return naive


def expire_stale_group_invites(*, now: datetime | None = None) -> int:
    """
    Automatically expires PENDING_CONSENT group reservations past invite_expires_at
    so stale invitations cannot block seats or attendees indefinitely (LIB-02 Alt 1.b, LIB-05 Alt 1.a).
    """
    current_time = now or timezone.now()
    expired_count = 0
    with transaction.atomic():
        stale_qs = (
            Reservation.objects.select_for_update()
            .select_related("creator")
            .filter(
                status=Reservation.Status.PENDING_CONSENT,
                invite_expires_at__isnull=False,
                invite_expires_at__lte=current_time,
            )
        )
        for res in stale_qs:
            res.status = Reservation.Status.CANCELLED
            res.save(update_fields=["status"])
            res.allocations.filter(
                status=AttendeeSessionAllocation.AllocationStatus.PENDING
            ).update(status=AttendeeSessionAllocation.AllocationStatus.CANCELLED)
            log_audit(
                actor=None,
                module="library",
                action="GROUP_INVITE_EXPIRED",
                target_type="Reservation",
                target_id=res.id,
                reason="Group booking consent deadline elapsed before all invitees accepted.",
            )
            notify_user(
                recipient=res.creator,
                module="library",
                title="Group Reservation Invite Expired",
                message=f"Your group booking for {res.operational_date} expired because not all invitees accepted in time.",
                link_url=f"/library/?date={res.operational_date.isoformat()}",
            )
            expired_count += 1
    return expired_count


def is_study_carrel_seat(seat: LibrarySeat) -> bool:
    """Returns True if the seat belongs to Study Carrels (individual quiet study only)."""
    code = (seat.seat_code or "").lower()
    zname = (seat.zone.name or "").lower()
    return (
        "carrel" in zname
        or "kernel" in zname
        or "carrel" in code
        or "kernel" in code
        or code.startswith("cr-")
    )


def _validate_attendee_limits(
    *,
    attendee: User,
    requested_sessions: list[LibrarySession],
    operational_date: date,
    policy: BookingPolicy,
    exclude_reservation_id: UUID | None = None,
) -> None:
    """Enforces BR-LIB-03, BR-LIB-04, BR-LIB-05, and BR-LIB-11 across ALL reservation creators."""
    existing_qs = AttendeeSessionAllocation.objects.filter(
        attendee=attendee,
        session__session_date=operational_date,
        status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
    )
    if exclude_reservation_id:
        existing_qs = existing_qs.exclude(reservation_id=exclude_reservation_id)

    if existing_qs.exists() and not policy.allow_multiple_bookings_per_day:
        raise ValidationError(
            f"{attendee.institutional_id} already has an active or pending booking on {operational_date} "
            "(daily limit applies across all creators, blocking proxy/reciprocal bookings)."
        )

    # Anti-manipulation cancel/rebook guard (BR-LIB-11)
    if exclude_reservation_id is None:
        cancelled_today = Reservation.objects.filter(
            creator=attendee,
            operational_date=operational_date,
            status=Reservation.Status.CANCELLED,
            cancelled_at__isnull=False,
        ).count()
        if cancelled_today >= policy.max_daily_cancellations:
            raise ValidationError(
                f"{attendee.institutional_id} reached the daily cancellation/rebook limit "
                f"({policy.max_daily_cancellations}) on {operational_date} (BR-LIB-11)."
            )

    req_slots = sorted({s.slot_order for s in requested_sessions})
    if len(req_slots) != len(requested_sessions):
        raise ValidationError(f"Duplicate session requested for {attendee.institutional_id}.")

    effective_max_sessions = min(
        policy.max_consecutive_sessions, MAX_SESSIONS_PER_STUDENT_PER_DAY
    )
    if len(req_slots) > effective_max_sessions:
        raise ValidationError(
            f"{attendee.institutional_id} cannot book more than {effective_max_sessions} "
            f"sessions in a day (applies to both individual and group bookings)."
        )

    # Enforce cumulative daily 2-session cap across all active/held/used allocations on this date
    cumulative_day_qs = AttendeeSessionAllocation.objects.filter(
        attendee=attendee,
        session__session_date=operational_date,
        status__in=[
            AttendeeSessionAllocation.AllocationStatus.PENDING,
            AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
            AttendeeSessionAllocation.AllocationStatus.CHECKED_IN,
            AttendeeSessionAllocation.AllocationStatus.NO_SHOW,
            AttendeeSessionAllocation.AllocationStatus.RELEASED,
        ],
    )
    if exclude_reservation_id:
        cumulative_day_qs = cumulative_day_qs.exclude(reservation_id=exclude_reservation_id)
    if cumulative_day_qs.count() + len(req_slots) > MAX_SESSIONS_PER_STUDENT_PER_DAY:
        raise ValidationError(
            f"{attendee.institutional_id} cannot exceed {MAX_SESSIONS_PER_STUDENT_PER_DAY} total sessions "
            f"on {operational_date} across individual and group bookings."
        )

    for prev_slot, next_slot in zip(req_slots, req_slots[1:]):
        if next_slot - prev_slot != 1:
            raise ValidationError(
                f"Requested sessions for {attendee.institutional_id} must be consecutive."
            )


def create_reservation(
    *,
    creator: User,
    operational_date: date,
    items: list[AllocationRequestItem],
    idempotency_key: str | None = None,
    supervisor_override_by: User | None = None,
    override_reason: str = "",
    now: datetime | None = None,
) -> Reservation:
    """
    Concurrency-safe reservation creation:
    1. Expire stale pending group invitations.
    2. Lock all attendee User rows in ascending UUID order.
    3. Lock LibrarySession and LibrarySeat rows in ascending ID order.
    4. Validate closures, attendee quotas/anti-proxy rules, and held/confirmed seat availability.
    5. Commit reservation, per-attendee allocations, notifications, and immutable audit event atomically.
    """
    if creator.role != OperationalRole.STUDENT and supervisor_override_by is None:
        raise PermissionDenied("Only students can create standard reservations.")
    if not items:
        raise ValidationError("Select at least one seat and session.")

    current_time = now or timezone.now()
    expire_stale_group_invites(now=current_time)

    # Enforce 1-day advance booking window: students can only book for today or tomorrow
    if supervisor_override_by is None:
        today_local = timezone.localtime(current_time).date()
        max_advance_date = today_local + timedelta(days=1)
        if operational_date < today_local or operational_date > max_advance_date:
            raise ValidationError(
                "Seats can only be booked for today or tomorrow (maximum 1 day in advance)."
            )

    if idempotency_key:
        existing = Reservation.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing

    policy = BookingPolicy.get_active()
    attendee_ids = sorted({i.attendee_id for i in items})
    session_ids = sorted({i.session_id for i in items})
    seat_ids = sorted({i.seat_id for i in items})
    invitee_ids = {uid for uid in attendee_ids if uid != creator.id}
    if len(invitee_ids) > MAX_GROUP_INVITEES or len(attendee_ids) > MAX_GROUP_ATTENDEES or len(seat_ids) > MAX_GROUP_ATTENDEES:
        raise ValidationError(
            f"Group bookings allow at most {MAX_GROUP_INVITEES} invitees "
            f"({MAX_GROUP_ATTENDEES} total seats including the host)."
        )
    is_group = len(attendee_ids) > 1 or any(uid != creator.id for uid in attendee_ids)

    try:
        with transaction.atomic():
            locked_users = {
                u.id: u
                for u in User.objects.select_for_update().filter(id__in=attendee_ids).order_by("id")
            }
            if len(locked_users) != len(attendee_ids):
                raise ValidationError("One or more attendee IDs could not be found.")
            for u in locked_users.values():
                if not u.is_active or u.role != OperationalRole.STUDENT:
                    raise ValidationError(f"{u.institutional_id} is not an eligible active student.")

            locked_sessions = {
                s.id: s
                for s in LibrarySession.objects.select_for_update()
                .filter(id__in=session_ids)
                .order_by("id")
            }
            if len(locked_sessions) != len(session_ids):
                raise ValidationError("One or more selected sessions do not exist.")

            locked_seats = {
                st.id: st
                for st in LibrarySeat.objects.select_for_update()
                .select_related("zone")
                .filter(id__in=seat_ids)
                .order_by("id")
            }
            if len(locked_seats) != len(seat_ids):
                raise ValidationError("One or more selected seats do not exist.")

            for item in items:
                session = locked_sessions[item.session_id]
                seat = locked_seats[item.seat_id]
                if session.session_date != operational_date:
                    raise ValidationError("All sessions must belong to the chosen operational date.")
                if session.is_closed or not seat.is_active or seat.zone.is_closed:
                    raise ValidationError(f"Seat {seat.seat_code} or session {session.label} is closed.")
                if SeatClosure.objects.filter(seat=seat, session=session).exists():
                    raise ValidationError(
                        f"Seat {seat.seat_code} is temporarily closed for {session.label}."
                    )

            if supervisor_override_by is None:
                by_attendee: dict[UUID, list[LibrarySession]] = {}
                for item in items:
                    by_attendee.setdefault(item.attendee_id, []).append(
                        locked_sessions[item.session_id]
                    )
                for aid, req_sessions in by_attendee.items():
                    _validate_attendee_limits(
                        attendee=locked_users[aid],
                        requested_sessions=req_sessions,
                        operational_date=operational_date,
                        policy=policy,
                    )
            else:
                if supervisor_override_by.role != OperationalRole.LIBRARY_SUPERVISOR:
                    raise PermissionDenied("Only a Library Supervisor may authorize an override.")
                if not override_reason.strip():
                    raise ValidationError("Supervisor override requires a documented reason.")

            seen_pairs: set[tuple[int, int]] = set()
            for item in items:
                seat_obj = locked_seats[item.seat_id]
                if is_group and supervisor_override_by is None and is_study_carrel_seat(seat_obj):
                    raise ValidationError(
                        f"Seat {seat_obj.seat_code} is a Study Carrel and cannot be booked in a group reservation."
                    )
                pair = (item.seat_id, item.session_id)
                if pair in seen_pairs:
                    raise ValidationError("Cannot assign two attendees to the same seat and session.")
                seen_pairs.add(pair)
                if AttendeeSessionAllocation.objects.filter(
                    seat_id=item.seat_id,
                    session_id=item.session_id,
                    status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
                ).exists():
                    raise ValidationError(
                        f"Seat {locked_seats[item.seat_id].seat_code} is already reserved for "
                        f"{locked_sessions[item.session_id].label}."
                    )

            has_other_invitees = any(i.attendee_id != creator.id for i in items)
            res_status = (
                Reservation.Status.PENDING_CONSENT
                if (is_group and has_other_invitees and supervisor_override_by is None)
                else Reservation.Status.CONFIRMED
            )
            invite_expires_at = (
                current_time + timedelta(minutes=policy.invite_expiry_minutes)
                if res_status == Reservation.Status.PENDING_CONSENT
                else None
            )

            reservation = Reservation.objects.create(
                creator=creator,
                operational_date=operational_date,
                booking_type=(
                    Reservation.BookingType.GROUP if is_group else Reservation.BookingType.INDIVIDUAL
                ),
                status=res_status,
                idempotency_key=idempotency_key,
                invite_expires_at=invite_expires_at,
                override_by=supervisor_override_by,
                override_reason=override_reason.strip(),
            )

            invited_user_ids: set[UUID] = set()
            for item in items:
                needs_consent = item.attendee_id != creator.id and supervisor_override_by is None
                if needs_consent:
                    invited_user_ids.add(item.attendee_id)
                AttendeeSessionAllocation.objects.create(
                    reservation=reservation,
                    attendee_id=item.attendee_id,
                    seat_id=item.seat_id,
                    session_id=item.session_id,
                    consent_status=(
                        AttendeeSessionAllocation.ConsentStatus.PENDING
                        if needs_consent
                        else AttendeeSessionAllocation.ConsentStatus.NOT_REQUIRED
                    ),
                    status=(
                        AttendeeSessionAllocation.AllocationStatus.PENDING
                        if res_status == Reservation.Status.PENDING_CONSENT
                        else AttendeeSessionAllocation.AllocationStatus.CONFIRMED
                    ),
                )

            log_audit(
                actor=supervisor_override_by or creator,
                module="library",
                action="RESERVATION_OVERRIDE" if supervisor_override_by else "RESERVATION_CREATED",
                target_type="Reservation",
                target_id=reservation.id,
                reason=override_reason.strip(),
                metadata={
                    "type": reservation.booking_type,
                    "status": reservation.status,
                    "attendee_count": len(attendee_ids),
                },
            )

            for uid in invited_user_ids:
                notify_user(
                    recipient=locked_users[uid],
                    module="library",
                    title="Group Study Invitation Pending Consent",
                    message=(
                        f"{creator.institutional_id} invited you to a group study reservation on "
                        f"{operational_date}. Accept before it expires in {policy.invite_expiry_minutes} minutes."
                    ),
                    link_url=f"/library/?date={operational_date.isoformat()}",
                )
            if supervisor_override_by:
                for uid in attendee_ids:
                    notify_user(
                        recipient=locked_users[uid],
                        module="library",
                        title="Supervisor Override Reservation Confirmed",
                        message=(
                            f"Library Supervisor {supervisor_override_by.institutional_id} confirmed an override "
                            f"reservation for you on {operational_date}."
                        ),
                        link_url=f"/library/?date={operational_date.isoformat()}",
                    )
            return reservation
    except IntegrityError as exc:
        raise ValidationError("Concurrent booking conflict detected. Please refresh.") from exc


def respond_to_group_invitation(
    *,
    attendee: User,
    reservation_id: UUID,
    accept: bool,
    now: datetime | None = None,
) -> Reservation:
    current_time = now or timezone.now()
    expire_stale_group_invites(now=current_time)
    policy = BookingPolicy.get_active()

    with transaction.atomic():
        reservation = (
            Reservation.objects.select_for_update()
            .select_related("creator")
            .get(id=reservation_id)
        )
        allocs = list(reservation.allocations.select_related("session", "seat", "attendee"))
        mine = [a for a in allocs if a.attendee_id == attendee.id and a.attendee_id != reservation.creator_id]
        if not mine:
            raise PermissionDenied("You are not an invitee on this reservation.")

        if (
            reservation.status != Reservation.Status.PENDING_CONSENT
            or (reservation.invite_expires_at and current_time >= reservation.invite_expires_at)
        ):
            if reservation.status == Reservation.Status.PENDING_CONSENT:
                reservation.status = Reservation.Status.CANCELLED
                reservation.save(update_fields=["status"])
                reservation.allocations.filter(
                    status=AttendeeSessionAllocation.AllocationStatus.PENDING
                ).update(status=AttendeeSessionAllocation.AllocationStatus.CANCELLED)
            raise ValidationError("Reservation invitation has expired or is no longer pending consent.")

        if not accept:
            for a in allocs:
                if a.attendee_id == attendee.id:
                    a.consent_status = AttendeeSessionAllocation.ConsentStatus.DECLINED
                a.status = AttendeeSessionAllocation.AllocationStatus.CANCELLED
                a.save(update_fields=["consent_status", "status"])
            reservation.status = Reservation.Status.CANCELLED
            reservation.save(update_fields=["status"])
            log_audit(
                actor=attendee,
                module="library",
                action="GROUP_INVITE_DECLINED",
                target_type="Reservation",
                target_id=reservation.id,
            )
            notify_user(
                recipient=reservation.creator,
                module="library",
                title="Group Study Invitation Declined",
                message=(
                    f"{attendee.institutional_id} declined your group reservation on "
                    f"{reservation.operational_date}. Held seats have been released."
                ),
                link_url=f"/library/?date={reservation.operational_date.isoformat()}",
            )
            return reservation

        for a in mine:
            a.consent_status = AttendeeSessionAllocation.ConsentStatus.ACCEPTED
            a.save(update_fields=["consent_status"])

        log_audit(
            actor=attendee,
            module="library",
            action="GROUP_INVITE_ACCEPTED",
            target_type="Reservation",
            target_id=reservation.id,
        )

        if not any(
            a.consent_status == AttendeeSessionAllocation.ConsentStatus.PENDING for a in allocs
        ):
            attendee_ids = sorted({a.attendee_id for a in allocs})
            session_ids = sorted({a.session_id for a in allocs})
            seat_ids = sorted({a.seat_id for a in allocs})

            locked_users = {
                u.id: u
                for u in User.objects.select_for_update().filter(id__in=attendee_ids).order_by("id")
            }
            list(LibrarySession.objects.select_for_update().filter(id__in=session_ids).order_by("id"))
            list(LibrarySeat.objects.select_for_update().filter(id__in=seat_ids).order_by("id"))

            by_attendee: dict[UUID, list[LibrarySession]] = {}
            for a in allocs:
                by_attendee.setdefault(a.attendee_id, []).append(a.session)
                if (
                    AttendeeSessionAllocation.objects.filter(
                        seat_id=a.seat_id,
                        session_id=a.session_id,
                        status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
                    )
                    .exclude(reservation_id=reservation.id)
                    .exists()
                ):
                    raise ValidationError(
                        f"Seat {a.seat.seat_code} was taken before group confirmation."
                    )

            for aid, req_sessions in by_attendee.items():
                _validate_attendee_limits(
                    attendee=locked_users[aid],
                    requested_sessions=req_sessions,
                    operational_date=reservation.operational_date,
                    policy=policy,
                    exclude_reservation_id=reservation.id,
                )

            for a in allocs:
                a.status = AttendeeSessionAllocation.AllocationStatus.CONFIRMED
                a.save(update_fields=["status"])
            reservation.status = Reservation.Status.CONFIRMED
            reservation.save(update_fields=["status"])
            log_audit(
                actor=attendee,
                module="library",
                action="GROUP_RESERVATION_CONFIRMED",
                target_type="Reservation",
                target_id=reservation.id,
            )
            for uid in attendee_ids:
                notify_user(
                    recipient=locked_users[uid],
                    module="library",
                    title="Group Reservation Confirmed",
                    message=(
                        f"All invitees accepted! Group reservation on {reservation.operational_date} "
                        f"is now CONFIRMED."
                    ),
                    link_url=f"/library/?date={reservation.operational_date.isoformat()}",
                )
        else:
            notify_user(
                recipient=reservation.creator,
                module="library",
                title="Invitee Accepted Group Study Slot",
                message=(
                    f"{attendee.institutional_id} accepted your group invite on {reservation.operational_date}. "
                    f"Waiting for remaining invitees."
                ),
                link_url=f"/library/?date={reservation.operational_date.isoformat()}",
            )
        return reservation


def modify_reservation(
    *,
    actor: User,
    reservation_id: UUID,
    items: list[AllocationRequestItem],
    now: datetime | None = None,
) -> Reservation:
    """
    Allows eligible seat/session changes before the earliest session starts (FR-LIB-14, LIB-06).
    If a group reservation's commitment changes, requests renewed consent from invitees (LIB-05 Alt 1.c).
    """
    if not items:
        raise ValidationError("Select at least one seat and session for modification.")

    current_time = now or timezone.localtime()
    expire_stale_group_invites(now=current_time)
    policy = BookingPolicy.get_active()

    try:
        with transaction.atomic():
            reservation = Reservation.objects.select_for_update().get(id=reservation_id)
            if (
                reservation.creator_id != actor.id
                and actor.role != OperationalRole.LIBRARY_SUPERVISOR
            ):
                raise PermissionDenied("Only the reservation creator may modify this reservation.")

            if reservation.status not in {
                Reservation.Status.PENDING_CONSENT,
                Reservation.Status.CONFIRMED,
            }:
                raise ValidationError("Only pending or confirmed reservations can be modified.")

            old_allocs = list(reservation.allocations.select_related("session"))
            if any(
                a.status == AttendeeSessionAllocation.AllocationStatus.CHECKED_IN
                for a in old_allocs
            ):
                raise ValidationError("Cannot modify a reservation after check-in has occurred.")

            if old_allocs:
                earliest_start = min(
                    _combine_local(a.session.session_date, a.session.start_time)
                    for a in old_allocs
                )
                if current_time >= earliest_start:
                    raise ValidationError(
                        "Cannot modify a reservation after its scheduled session has started."
                    )

            attendee_ids = sorted({i.attendee_id for i in items})
            session_ids = sorted({i.session_id for i in items})
            seat_ids = sorted({i.seat_id for i in items})
            mod_invitee_ids = {uid for uid in attendee_ids if uid != reservation.creator_id}
            if (
                len(mod_invitee_ids) > MAX_GROUP_INVITEES
                or len(attendee_ids) > MAX_GROUP_ATTENDEES
                or len(seat_ids) > MAX_GROUP_ATTENDEES
            ):
                raise ValidationError(
                    f"Group bookings allow at most {MAX_GROUP_INVITEES} invitees "
                    f"({MAX_GROUP_ATTENDEES} total seats including the host)."
                )

            locked_users = {
                u.id: u
                for u in User.objects.select_for_update().filter(id__in=attendee_ids).order_by("id")
            }
            locked_sessions = {
                s.id: s
                for s in LibrarySession.objects.select_for_update()
                .filter(id__in=session_ids)
                .order_by("id")
            }
            locked_seats = {
                st.id: st
                for st in LibrarySeat.objects.select_for_update()
                .select_related("zone")
                .filter(id__in=seat_ids)
                .order_by("id")
            }

            if len(locked_users) != len(attendee_ids) or len(locked_sessions) != len(session_ids) or len(locked_seats) != len(seat_ids):
                raise ValidationError("Invalid attendee, seat, or session in modification request.")

            for item in items:
                sess = locked_sessions[item.session_id]
                seat = locked_seats[item.seat_id]
                if sess.session_date != reservation.operational_date:
                    raise ValidationError("Modified sessions must remain on the reservation's operational date.")
                if _combine_local(sess.session_date, sess.start_time) <= current_time:
                    raise ValidationError(f"Session {sess.label} has already started.")
                if sess.is_closed or not seat.is_active or seat.zone.is_closed:
                    raise ValidationError(f"Seat {seat.seat_code} or session {sess.label} is closed.")
                if SeatClosure.objects.filter(seat=seat, session=sess).exists():
                    raise ValidationError(
                        f"Seat {seat.seat_code} is temporarily closed for {sess.label}."
                    )

            by_attendee: dict[UUID, list[LibrarySession]] = {}
            seen_pairs: set[tuple[int, int]] = set()
            for item in items:
                seat_obj = locked_seats[item.seat_id]
                if reservation.booking_type == Reservation.BookingType.GROUP and is_study_carrel_seat(seat_obj):
                    raise ValidationError(
                        f"Seat {seat_obj.seat_code} is a Study Carrel and cannot be booked in a group reservation."
                    )
                pair = (item.seat_id, item.session_id)
                if pair in seen_pairs:
                    raise ValidationError("Cannot assign two attendees to the same seat and session.")
                seen_pairs.add(pair)
                by_attendee.setdefault(item.attendee_id, []).append(
                    locked_sessions[item.session_id]
                )
                if (
                    AttendeeSessionAllocation.objects.filter(
                        seat_id=item.seat_id,
                        session_id=item.session_id,
                        status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
                    )
                    .exclude(reservation_id=reservation.id)
                    .exists()
                ):
                    raise ValidationError(
                        f"Seat {locked_seats[item.seat_id].seat_code} is already taken for "
                        f"{locked_sessions[item.session_id].label}."
                    )

            for aid, req_sessions in by_attendee.items():
                _validate_attendee_limits(
                    attendee=locked_users[aid],
                    requested_sessions=req_sessions,
                    operational_date=reservation.operational_date,
                    policy=policy,
                    exclude_reservation_id=reservation.id,
                )

            has_other_invitees = any(i.attendee_id != reservation.creator_id for i in items)
            is_group = len(attendee_ids) > 1 or has_other_invitees
            res_status = (
                Reservation.Status.PENDING_CONSENT
                if has_other_invitees
                else Reservation.Status.CONFIRMED
            )
            reservation.booking_type = (
                Reservation.BookingType.GROUP if is_group else Reservation.BookingType.INDIVIDUAL
            )
            reservation.status = res_status
            reservation.invite_expires_at = (
                current_time + timedelta(minutes=policy.invite_expiry_minutes)
                if has_other_invitees
                else None
            )
            reservation.save(update_fields=["booking_type", "status", "invite_expires_at"])

            reservation.allocations.all().delete()
            invited_ids: set[UUID] = set()
            for item in items:
                needs_consent = item.attendee_id != reservation.creator_id
                if needs_consent:
                    invited_ids.add(item.attendee_id)
                AttendeeSessionAllocation.objects.create(
                    reservation=reservation,
                    attendee_id=item.attendee_id,
                    seat_id=item.seat_id,
                    session_id=item.session_id,
                    consent_status=(
                        AttendeeSessionAllocation.ConsentStatus.PENDING
                        if needs_consent
                        else AttendeeSessionAllocation.ConsentStatus.NOT_REQUIRED
                    ),
                    status=(
                        AttendeeSessionAllocation.AllocationStatus.PENDING
                        if has_other_invitees
                        else AttendeeSessionAllocation.AllocationStatus.CONFIRMED
                    ),
                )

            log_audit(
                actor=actor,
                module="library",
                action="RESERVATION_MODIFIED",
                target_type="Reservation",
                target_id=reservation.id,
                metadata={"status": reservation.status, "renewed_consent": has_other_invitees},
            )

            for uid in invited_ids:
                notify_user(
                    recipient=locked_users[uid],
                    module="library",
                    title="Group Reservation Modified — Renewed Consent Needed",
                    message=(
                        f"{actor.institutional_id} updated the group study reservation on "
                        f"{reservation.operational_date}. Please review and accept the updated slot."
                    ),
                    link_url=f"/library/?date={reservation.operational_date.isoformat()}",
                )
            return reservation
    except IntegrityError as exc:
        raise ValidationError("Concurrent modification conflict detected.") from exc


def cancel_reservation(*, actor: User, reservation_id: UUID, reason: str = "") -> Reservation:
    with transaction.atomic():
        reservation = (
            Reservation.objects.select_for_update()
            .select_related("creator")
            .get(id=reservation_id)
        )
        is_allowed = (
            reservation.creator_id == actor.id
            or actor.role in {OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR}
        )
        if not is_allowed:
            raise PermissionDenied("Not authorized to cancel this reservation.")
        if reservation.status == Reservation.Status.CANCELLED:
            return reservation

        allocs = list(reservation.allocations.select_related("attendee"))
        reservation.status = Reservation.Status.CANCELLED
        if actor.role == OperationalRole.STUDENT:
            reservation.cancelled_at = timezone.now()
            reservation.save(update_fields=["status", "cancelled_at"])
        else:
            reservation.save(update_fields=["status"])

        reservation.allocations.filter(
            status__in=[
                AttendeeSessionAllocation.AllocationStatus.PENDING,
                AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
            ]
        ).update(status=AttendeeSessionAllocation.AllocationStatus.CANCELLED)

        log_audit(
            actor=actor,
            module="library",
            action="RESERVATION_CANCELLED",
            target_type="Reservation",
            target_id=reservation.id,
            reason=reason,
        )

        notified: set[UUID] = set()
        for a in allocs:
            if a.attendee_id != actor.id and a.attendee_id not in notified:
                notified.add(a.attendee_id)
                notify_user(
                    recipient=a.attendee,
                    module="library",
                    title="Library Reservation Cancelled",
                    message=(
                        f"Reservation on {reservation.operational_date} was cancelled by "
                        f"{actor.institutional_id}. Reason: {reason or 'Operational/user cancellation'}."
                    ),
                    link_url=f"/library/?date={reservation.operational_date.isoformat()}",
                )
        return reservation


def check_in_allocation(
    *,
    actor: User,
    allocation_id: UUID,
    now: datetime | None = None,
) -> AttendeeSessionAllocation:
    policy = BookingPolicy.get_active()
    current_time = now or timezone.localtime()

    with transaction.atomic():
        alloc = (
            AttendeeSessionAllocation.objects.select_for_update()
            .select_related("session", "seat")
            .get(id=allocation_id)
        )
        is_staff = actor.role in {OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR}
        is_allowed = actor.id == alloc.attendee_id or is_staff
        if not is_allowed:
            raise PermissionDenied("Not authorized to check in this allocation.")
        if alloc.status != AttendeeSessionAllocation.AllocationStatus.CONFIRMED:
            raise ValidationError("Only confirmed allocations can be checked in.")

        session_start = _combine_local(alloc.session.session_date, alloc.session.start_time)
        session_end = _combine_local(alloc.session.session_date, alloc.session.end_time)
        earliest_open = session_start - timedelta(minutes=15)
        grace_deadline = session_start + timedelta(minutes=policy.checkin_grace_minutes)

        if not is_staff:
            # LIB-07 Alt 1.a & 1.c: Student self check-in strictly inside active grace window
            if current_time < earliest_open:
                raise ValidationError(
                    f"Self check-in opens 15 minutes before {alloc.session.label} starts."
                )
            if current_time > grace_deadline:
                raise ValidationError(
                    f"Self check-in grace period ({policy.checkin_grace_minutes} min) has elapsed for {alloc.session.label}."
                )
        else:
            if current_time > session_end:
                raise ValidationError(f"Cannot check in after {alloc.session.label} has ended.")

        alloc.status = AttendeeSessionAllocation.AllocationStatus.CHECKED_IN
        alloc.checked_in_at = current_time
        alloc.checked_in_by = actor
        alloc.save(update_fields=["status", "checked_in_at", "checked_in_by"])
        log_audit(
            actor=actor,
            module="library",
            action="ATTENDEE_CHECKED_IN",
            target_type="AttendeeSessionAllocation",
            target_id=alloc.id,
            metadata={"by_staff": is_staff, "seat": alloc.seat.seat_code},
        )
        return alloc


def set_allocation_hold_exception(
    *,
    actor: User,
    allocation_id: UUID,
    hold: bool,
    reason: str = "",
) -> AttendeeSessionAllocation:
    """Authorized staff hold exception preventing automatic no-show seat release (LIB-11 Alt 1.b)."""
    if actor.role not in {OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR}:
        raise PermissionDenied("Only library staff/supervisors may set a no-show hold exception.")
    if hold and not reason.strip():
        raise ValidationError("A documented reason is required when placing a no-show hold exception.")

    with transaction.atomic():
        alloc = AttendeeSessionAllocation.objects.select_for_update().get(id=allocation_id)
        alloc.hold_exception = hold
        alloc.hold_reason = reason.strip() if hold else ""
        alloc.save(update_fields=["hold_exception", "hold_reason"])
        log_audit(
            actor=actor,
            module="library",
            action="NO_SHOW_HOLD_SET" if hold else "NO_SHOW_HOLD_CLEARED",
            target_type="AttendeeSessionAllocation",
            target_id=alloc.id,
            reason=alloc.hold_reason,
        )
        return alloc


def identify_expired_no_shows(*, actor: User | None = None, now: datetime | None = None) -> int:
    """Stage 1 (FR-LIB-17): Marks overdue unchecked-in allocations as NO_SHOW unless held."""
    policy = BookingPolicy.get_active()
    current_time = now or timezone.localtime()
    identified = 0
    with transaction.atomic():
        candidates = (
            AttendeeSessionAllocation.objects.select_for_update()
            .select_related("session", "attendee")
            .filter(status=AttendeeSessionAllocation.AllocationStatus.CONFIRMED)
        )
        for alloc in candidates:
            start_dt = _combine_local(alloc.session.session_date, alloc.session.start_time)
            if current_time > start_dt + timedelta(minutes=policy.checkin_grace_minutes):
                if alloc.hold_exception:
                    log_audit(
                        actor=actor,
                        module="library",
                        action="NO_SHOW_HOLD_RETAINED",
                        target_type="AttendeeSessionAllocation",
                        target_id=alloc.id,
                        reason=alloc.hold_reason or "Authorized staff hold exception active.",
                    )
                    continue
                alloc.status = AttendeeSessionAllocation.AllocationStatus.NO_SHOW
                alloc.no_show_recorded_at = current_time
                alloc.save(update_fields=["status", "no_show_recorded_at"])
                log_audit(
                    actor=actor,
                    module="library",
                    action="NO_SHOW_IDENTIFIED",
                    target_type="AttendeeSessionAllocation",
                    target_id=alloc.id,
                    reason=f"Grace period ({policy.checkin_grace_minutes} min) elapsed without check-in.",
                )
                identified += 1
    return identified


def release_expired_no_shows(*, actor: User | None = None, now: datetime | None = None) -> int:
    """
    Two-stage no-show identification & seat release (FR-LIB-17, FR-LIB-18, LIB-11):
    Records NO_SHOW history (no_show_recorded_at + NO_SHOW_IDENTIFIED audit) and releases
    seat capacity (RELEASED + NO_SHOW_RELEASED audit), skipping authorized hold_exception rows.
    """
    policy = BookingPolicy.get_active()
    current_time = now or timezone.localtime()
    released = 0
    with transaction.atomic():
        candidates = (
            AttendeeSessionAllocation.objects.select_for_update()
            .select_related("session", "seat", "attendee")
            .filter(
                status__in=[
                    AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
                    AttendeeSessionAllocation.AllocationStatus.NO_SHOW,
                ]
            )
        )
        for alloc in candidates:
            start_dt = _combine_local(alloc.session.session_date, alloc.session.start_time)
            if current_time > start_dt + timedelta(minutes=policy.checkin_grace_minutes):
                if alloc.hold_exception:
                    log_audit(
                        actor=actor,
                        module="library",
                        action="NO_SHOW_HOLD_RETAINED",
                        target_type="AttendeeSessionAllocation",
                        target_id=alloc.id,
                        reason=alloc.hold_reason or "Authorized staff hold exception active.",
                    )
                    continue
                if alloc.no_show_recorded_at is None:
                    alloc.no_show_recorded_at = current_time
                    log_audit(
                        actor=actor,
                        module="library",
                        action="NO_SHOW_IDENTIFIED",
                        target_type="AttendeeSessionAllocation",
                        target_id=alloc.id,
                        reason=f"Grace period ({policy.checkin_grace_minutes} min) elapsed.",
                    )
                alloc.status = AttendeeSessionAllocation.AllocationStatus.RELEASED
                alloc.save(update_fields=["status", "no_show_recorded_at"])
                log_audit(
                    actor=actor,
                    module="library",
                    action="NO_SHOW_RELEASED",
                    target_type="AttendeeSessionAllocation",
                    target_id=alloc.id,
                    reason=f"Seat {alloc.seat.seat_code} released after no-show past {policy.checkin_grace_minutes} min grace.",
                )
                notify_user(
                    recipient=alloc.attendee,
                    module="library",
                    title="Seat Released Due to No-Show",
                    message=(
                        f"Seat {alloc.seat.seat_code} ({alloc.session.label} on {alloc.session.session_date}) "
                        f"was released after the {policy.checkin_grace_minutes}-minute check-in grace period."
                    ),
                    link_url=f"/library/?date={alloc.session.session_date.isoformat()}",
                )
                released += 1
    return released


def close_seat_temporarily(
    *,
    actor: User,
    seat: LibrarySeat,
    session: LibrarySession,
    reason: str,
    cancel_conflicts: bool = False,
) -> SeatClosure:
    """Closes a seat for a session, checking/resolving active reservation conflicts (LIB-08 Alt 1.a)."""
    if actor.role not in {OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR}:
        raise PermissionDenied("Only library staff or supervisors may close seats.")
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValidationError("A closure reason is mandatory.")

    with transaction.atomic():
        conflicts = list(
            AttendeeSessionAllocation.objects.select_for_update()
            .select_related("reservation", "attendee")
            .filter(
                seat=seat,
                session=session,
                status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
            )
        )
        if conflicts and not cancel_conflicts:
            raise ValidationError(
                f"Seat {seat.seat_code} has {len(conflicts)} active reservation(s) in {session.label}. "
                f"Check 'Cancel conflicting reservations' to resolve conflicts and proceed."
            )

        for alloc in conflicts:
            alloc.status = AttendeeSessionAllocation.AllocationStatus.CANCELLED
            alloc.save(update_fields=["status"])
            res = alloc.reservation
            if not res.allocations.filter(
                status__in=AttendeeSessionAllocation.HOLDING_STATUSES
            ).exists():
                res.status = Reservation.Status.CANCELLED
                res.save(update_fields=["status"])
            notify_user(
                recipient=alloc.attendee,
                module="library",
                title="Reserved Seat Temporarily Closed",
                message=(
                    f"Seat {seat.seat_code} ({session.label} on {session.session_date}) was closed by library staff: "
                    f"{clean_reason}. Please book an alternative seat."
                ),
                link_url=f"/library/?date={session.session_date.isoformat()}",
            )

        closure, _ = SeatClosure.objects.update_or_create(
            seat=seat,
            session=session,
            defaults={"reason": clean_reason, "closed_by": actor},
        )
        log_audit(
            actor=actor,
            module="library",
            action="SEAT_CLOSED_TEMPORARILY",
            target_type="LibrarySeat",
            target_id=seat.id,
            reason=clean_reason,
            metadata={"session_id": session.id, "conflicts_cancelled": len(conflicts)},
        )
        return closure


def reopen_seat_closure(*, actor: User, closure_id: int) -> tuple[str, date]:
    if actor.role not in {OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR}:
        raise PermissionDenied("Only library staff or supervisors may reopen seats.")
    with transaction.atomic():
        closure = SeatClosure.objects.select_related("seat", "session").get(id=closure_id)
        seat_code = closure.seat.seat_code
        seat_id = closure.seat_id
        op_date = closure.session.session_date
        session_label = closure.session.label
        closure.delete()
        log_audit(
            actor=actor,
            module="library",
            action="SEAT_REOPENED",
            target_type="LibrarySeat",
            target_id=seat_id,
            reason=f"Reopened {seat_code} for {session_label}",
        )
        return seat_code, op_date


def set_zone_closure(
    *,
    actor: User,
    zone: LibraryZone,
    close: bool,
    reason: str = "",
    cancel_conflicts: bool = False,
) -> LibraryZone:
    if actor.role not in {OperationalRole.LIBRARY_STAFF, OperationalRole.LIBRARY_SUPERVISOR}:
        raise PermissionDenied("Only library staff or supervisors may manage zone closures.")
    clean_reason = reason.strip()
    if close and not clean_reason:
        raise ValidationError("A closure reason is required when closing a zone.")

    with transaction.atomic():
        if close:
            today = timezone.localdate()
            conflicts = list(
                AttendeeSessionAllocation.objects.select_for_update()
                .select_related("reservation", "attendee", "session", "seat")
                .filter(
                    seat__zone=zone,
                    session__session_date__gte=today,
                    status__in=AttendeeSessionAllocation.HOLDING_STATUSES,
                )
            )
            if conflicts and not cancel_conflicts:
                raise ValidationError(
                    f"Zone '{zone.name}' has {len(conflicts)} active upcoming allocation(s). "
                    f"Confirm conflict cancellation before closing the zone."
                )
            for alloc in conflicts:
                alloc.status = AttendeeSessionAllocation.AllocationStatus.CANCELLED
                alloc.save(update_fields=["status"])
                res = alloc.reservation
                if not res.allocations.filter(
                    status__in=AttendeeSessionAllocation.HOLDING_STATUSES
                ).exists():
                    res.status = Reservation.Status.CANCELLED
                    res.save(update_fields=["status"])
                notify_user(
                    recipient=alloc.attendee,
                    module="library",
                    title="Library Zone Temporarily Closed",
                    message=(
                        f"{zone.name} was temporarily closed ({clean_reason}). "
                        f"Your allocation on {alloc.session.session_date} was released."
                    ),
                    link_url="/library/",
                )
            zone.is_closed = True
            zone.closure_reason = clean_reason
            zone.save(update_fields=["is_closed", "closure_reason"])
            log_audit(
                actor=actor,
                module="library",
                action="ZONE_CLOSED",
                target_type="LibraryZone",
                target_id=zone.id,
                reason=clean_reason,
                metadata={"conflicts_cancelled": len(conflicts)},
            )
        else:
            zone.is_closed = False
            zone.closure_reason = ""
            zone.save(update_fields=["is_closed", "closure_reason"])
            log_audit(
                actor=actor,
                module="library",
                action="ZONE_REOPENED",
                target_type="LibraryZone",
                target_id=zone.id,
                reason=clean_reason or "Zone reopened for normal operations",
            )
        return zone
