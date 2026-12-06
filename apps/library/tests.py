from __future__ import annotations

from datetime import datetime, time, timedelta
import tempfile

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import AuditEvent, Notification, OperationalRole, User
from apps.library.models import (
    AttendeeSessionAllocation,
    BookingPolicy,
    LibrarySeat,
    LibrarySession,
    LibraryZone,
    Reservation,
    SeatClosure,
)
from apps.library.services import (
    AllocationRequestItem,
    cancel_reservation,
    check_in_allocation,
    close_seat_temporarily,
    create_reservation,
    expire_stale_group_invites,
    modify_reservation,
    release_expired_no_shows,
    respond_to_group_invitation,
    set_allocation_hold_exception,
)


@override_settings(MEDIA_ROOT=tempfile.gettempdir())
class LibrarySRSTestSuite(TestCase):
    """Covers SRS Section 35 Library test cases TC-LIB-001 through TC-LIB-010."""

    def setUp(self) -> None:
        self.policy = BookingPolicy.objects.create(
            max_consecutive_sessions=2,
            allow_multiple_bookings_per_day=False,
            checkin_grace_minutes=15,
            invite_expiry_minutes=30,
            max_daily_cancellations=2,
            is_active=True,
        )
        self.zone = LibraryZone.objects.create(name="Quiet Zone", floor_no=2)
        self.seat1 = LibrarySeat.objects.create(zone=self.zone, seat_code="Q-101")
        self.seat2 = LibrarySeat.objects.create(zone=self.zone, seat_code="Q-102")
        self.seat3 = LibrarySeat.objects.create(zone=self.zone, seat_code="Q-103")

        self.op_date = timezone.localdate() + timedelta(days=1)
        self.s1 = LibrarySession.objects.create(
            session_date=self.op_date,
            slot_order=1,
            label="Slot 1 (09:00-11:00)",
            start_time=time(9, 0),
            end_time=time(11, 0),
        )
        self.s2 = LibrarySession.objects.create(
            session_date=self.op_date,
            slot_order=2,
            label="Slot 2 (11:00-13:00)",
            start_time=time(11, 0),
            end_time=time(13, 0),
        )
        self.s3 = LibrarySession.objects.create(
            session_date=self.op_date,
            slot_order=3,
            label="Slot 3 (14:00-16:00)",
            start_time=time(14, 0),
            end_time=time(16, 0),
        )

        self.stu_a = User.objects.create_user(
            username="stu_a",
            institutional_id="101-11-101",
            email="stua@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        self.stu_b = User.objects.create_user(
            username="stu_b",
            institutional_id="102-11-102",
            email="stub@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        self.stu_c = User.objects.create_user(
            username="stu_c",
            institutional_id="103-11-103",
            email="stuc@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        self.staff = User.objects.create_user(
            username="libstaff_t",
            institutional_id="LIB-STF-99",
            email="libstaff@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.LIBRARY_STAFF,
            email_verified=True,
        )
        self.supervisor = User.objects.create_user(
            username="libsup_t",
            institutional_id="LIB-SUP-99",
            email="libsup@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.LIBRARY_SUPERVISOR,
            email_verified=True,
        )

    def _aware_dt(self, d, t) -> datetime:
        return timezone.make_aware(datetime.combine(d, t), timezone.get_current_timezone())

    def test_tc_lib_001_valid_individual_booking_within_policy(self):
        res = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s2.id),
            ],
        )
        self.assertEqual(res.status, Reservation.Status.CONFIRMED)
        self.assertEqual(res.allocations.count(), 2)
        self.assertTrue(
            AuditEvent.objects.filter(action="RESERVATION_CREATED", target_id=str(res.id)).exists()
        )

    def test_tc_lib_002_exceeding_max_consecutive_or_non_consecutive_sessions_rejected(self):
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_a,
                operational_date=self.op_date,
                items=[
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s2.id),
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s3.id),
                ],
            )
        # Non-consecutive (Slot 1 + Slot 3) must also fail
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_a,
                operational_date=self.op_date,
                items=[
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s3.id),
                ],
            )

    def test_tc_lib_003_same_day_rebooking_rejected(self):
        create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
        )
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_a,
                operational_date=self.op_date,
                items=[AllocationRequestItem(self.stu_a.id, self.seat2.id, self.s2.id)],
            )

    def test_tc_lib_004_group_attendee_already_at_daily_limit_rejected(self):
        create_reservation(
            creator=self.stu_b,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s1.id)],
        )
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_a,
                operational_date=self.op_date,
                items=[
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s2.id),
                    AllocationRequestItem(self.stu_b.id, self.seat3.id, self.s2.id),
                ],
            )

    def test_tc_lib_005_reciprocal_a_b_proxy_booking_blocked(self):
        # Student A creates a group invite including Student B (PENDING_CONSENT)
        res_ab = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s1.id),
            ],
        )
        self.assertEqual(res_ab.status, Reservation.Status.PENDING_CONSENT)

        # Student B attempting reciprocal B->A booking on the same operational day MUST fail
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_b,
                operational_date=self.op_date,
                items=[
                    AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s2.id),
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s2.id),
                ],
            )

    def test_tc_lib_006_declined_or_expired_group_invite_blocks_confirmation(self):
        # 1) Declined invite cancels reservation & releases seat
        res1 = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s1.id),
            ],
        )
        respond_to_group_invitation(attendee=self.stu_b, reservation_id=res1.id, accept=False)
        res1.refresh_from_db()
        self.assertEqual(res1.status, Reservation.Status.CANCELLED)

        # 2) Expired invite blocks late acceptance and releases held seats
        t0 = timezone.now()
        res2 = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s1.id),
            ],
            now=t0,
        )
        late_time = t0 + timedelta(minutes=35)
        with self.assertRaises(ValidationError):
            respond_to_group_invitation(
                attendee=self.stu_b,
                reservation_id=res2.id,
                accept=True,
                now=late_time,
            )
        expire_stale_group_invites(now=late_time)
        res2.refresh_from_db()
        self.assertEqual(res2.status, Reservation.Status.CANCELLED)

    def test_tc_lib_007_multi_attendee_distinct_session_allocations_and_all_consent(self):
        # Creator takes s1+s2 on seat1; Stu B takes s1 on seat2; Stu C takes s2 on seat3
        res = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s2.id),
                AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s1.id),
                AllocationRequestItem(self.stu_c.id, self.seat3.id, self.s2.id),
            ],
        )
        self.assertEqual(res.status, Reservation.Status.PENDING_CONSENT)
        self.assertEqual(res.allocations.count(), 4)
        self.assertTrue(Notification.objects.filter(recipient=self.stu_b, module="library").exists())
        self.assertTrue(Notification.objects.filter(recipient=self.stu_c, module="library").exists())

        # Stu B accepts -> still PENDING_CONSENT until Stu C accepts
        respond_to_group_invitation(attendee=self.stu_b, reservation_id=res.id, accept=True)
        res.refresh_from_db()
        self.assertEqual(res.status, Reservation.Status.PENDING_CONSENT)

        # Stu C accepts -> transitions to CONFIRMED
        respond_to_group_invitation(attendee=self.stu_c, reservation_id=res.id, accept=True)
        res.refresh_from_db()
        self.assertEqual(res.status, Reservation.Status.CONFIRMED)
        self.assertEqual(
            res.allocations.filter(
                status=AttendeeSessionAllocation.AllocationStatus.CONFIRMED
            ).count(),
            4,
        )

        # Exceeding 3 invitees (5 total attendees/seats) MUST be rejected
        stu_d = User.objects.create_user(
            username="stu_d", institutional_id="104-11-104", email="stud@diu.edu.bd",
            password="Password#2026", role=OperationalRole.STUDENT, email_verified=True,
        )
        stu_e = User.objects.create_user(
            username="stu_e", institutional_id="105-11-105", email="stue@diu.edu.bd",
            password="Password#2026", role=OperationalRole.STUDENT, email_verified=True,
        )
        seat4 = LibrarySeat.objects.create(zone=self.zone, seat_code="Q-104")
        seat5 = LibrarySeat.objects.create(zone=self.zone, seat_code="Q-105")
        next_day = self.op_date + timedelta(days=1)
        nd_s1 = LibrarySession.objects.create(
            session_date=next_day, slot_order=1, label="Slot 1", start_time=time(9, 0), end_time=time(11, 0)
        )
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_a,
                operational_date=next_day,
                items=[
                    AllocationRequestItem(self.stu_a.id, self.seat1.id, nd_s1.id),
                    AllocationRequestItem(self.stu_b.id, self.seat2.id, nd_s1.id),
                    AllocationRequestItem(self.stu_c.id, self.seat3.id, nd_s1.id),
                    AllocationRequestItem(stu_d.id, seat4.id, nd_s1.id),
                    AllocationRequestItem(stu_e.id, seat5.id, nd_s1.id),
                ],
            )

    def test_tc_lib_008_last_seat_contention_and_idempotency_guard(self):
        res_first = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
            idempotency_key="idem-seat1-s1",
        )
        # Duplicate retry with same idempotency_key returns same reservation without error
        res_retry = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
            idempotency_key="idem-seat1-s1",
        )
        self.assertEqual(res_first.id, res_retry.id)

        # Competing student attempting to book that last seat/session is blocked
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_b,
                operational_date=self.op_date,
                items=[AllocationRequestItem(self.stu_b.id, self.seat1.id, self.s1.id)],
            )

    def test_tc_lib_009_checkin_window_two_stage_noshow_release_and_hold_exception(self):
        res_a = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
        )
        res_b = create_reservation(
            creator=self.stu_b,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s1.id)],
        )
        res_c = create_reservation(
            creator=self.stu_c,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_c.id, self.seat3.id, self.s1.id)],
        )
        alloc_a = res_a.allocations.first()
        alloc_b = res_b.allocations.first()
        alloc_c = res_c.allocations.first()

        # Too early self check-in (1 hour before start) rejected (LIB-07 Alt 1.a)
        with self.assertRaises(ValidationError):
            check_in_allocation(
                actor=self.stu_a,
                allocation_id=alloc_a.id,
                now=self._aware_dt(self.op_date, time(8, 0)),
            )

        # Valid self check-in inside grace window succeeds
        check_in_allocation(
            actor=self.stu_a,
            allocation_id=alloc_a.id,
            now=self._aware_dt(self.op_date, time(9, 5)),
        )
        alloc_a.refresh_from_db()
        self.assertEqual(alloc_a.status, AttendeeSessionAllocation.AllocationStatus.CHECKED_IN)

        # Staff places hold exception on alloc_c (LIB-11 Alt 1.b)
        set_allocation_hold_exception(
            actor=self.staff,
            allocation_id=alloc_c.id,
            hold=True,
            reason="Student notified desk of shuttle delay",
        )

        # Sweep at 09:20 (past 15-min grace): alloc_b released, alloc_c retained, alloc_a untouched
        released = release_expired_no_shows(
            actor=self.staff,
            now=self._aware_dt(self.op_date, time(9, 20)),
        )
        self.assertEqual(released, 1)
        alloc_b.refresh_from_db()
        alloc_c.refresh_from_db()
        self.assertEqual(alloc_b.status, AttendeeSessionAllocation.AllocationStatus.RELEASED)
        self.assertIsNotNone(alloc_b.no_show_recorded_at)
        self.assertEqual(alloc_c.status, AttendeeSessionAllocation.AllocationStatus.CONFIRMED)
        self.assertTrue(
            AuditEvent.objects.filter(action="NO_SHOW_IDENTIFIED", target_id=str(alloc_b.id)).exists()
        )
        self.assertTrue(
            AuditEvent.objects.filter(action="NO_SHOW_RELEASED", target_id=str(alloc_b.id)).exists()
        )

    def test_tc_lib_010_modification_renews_consent_cancel_rebook_cap_and_override(self):
        # Group booking confirmed first
        before_start = self._aware_dt(self.op_date, time(8, 0))
        grp = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id),
                AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s1.id),
            ],
            now=before_start,
        )
        respond_to_group_invitation(
            attendee=self.stu_b, reservation_id=grp.id, accept=True, now=before_start
        )
        grp.refresh_from_db()
        self.assertEqual(grp.status, Reservation.Status.CONFIRMED)

        # Modifying group booking to Slot 2 resets status to PENDING_CONSENT (LIB-05 Alt 1.c)
        modify_reservation(
            actor=self.stu_a,
            reservation_id=grp.id,
            items=[
                AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s2.id),
                AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s2.id),
            ],
            now=before_start,
        )
        grp.refresh_from_db()
        self.assertEqual(grp.status, Reservation.Status.PENDING_CONSENT)

        # Cancel #1 and Cancel #2 by stu_a -> 3rd booking on same day blocked by BR-LIB-11
        cancel_reservation(actor=self.stu_a, reservation_id=grp.id, reason="Change of plan 1")
        r2 = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
        )
        cancel_reservation(actor=self.stu_a, reservation_id=r2.id, reason="Change of plan 2")

        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_a,
                operational_date=self.op_date,
                items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
            )

        # Library Supervisor audited override bypasses student quota with mandatory reason (FR-LIB-21)
        ovr = create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
            supervisor_override_by=self.supervisor,
            override_reason="Approved thesis defense preparation override",
        )
        self.assertEqual(ovr.status, Reservation.Status.CONFIRMED)
        self.assertTrue(
            AuditEvent.objects.filter(action="RESERVATION_OVERRIDE", target_id=str(ovr.id)).exists()
        )

        # Seat closure conflict check (LIB-08 Alt 1.a): warns without cancel_conflicts, resolves with it
        with self.assertRaises(ValidationError):
            close_seat_temporarily(
                actor=self.staff,
                seat=self.seat1,
                session=self.s1,
                reason="Broken desk lamp",
                cancel_conflicts=False,
            )
        closure = close_seat_temporarily(
            actor=self.staff,
            seat=self.seat1,
            session=self.s1,
            reason="Broken desk lamp",
            cancel_conflicts=True,
        )
        self.assertTrue(SeatClosure.objects.filter(id=closure.id).exists())

        # Library UI view renders dynamic zones & rules without errors
        self.client.force_login(self.stu_a)
        resp = self.client.get(reverse("library:index"), {"date": self.op_date.isoformat()})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Quiet Zone")
        self.assertContains(resp, "Active Booking Rules")

    def test_strict_two_sessions_per_day_cap_and_library_subpages(self):
        # Even if allow_multiple_bookings_per_day is enabled, a student still cannot exceed 2 sessions/day
        # across individual + group bookings combined
        self.policy.allow_multiple_bookings_per_day = True
        self.policy.max_consecutive_sessions = 4
        self.policy.save()

        # Stu A books 1 individual session (s1)
        create_reservation(
            creator=self.stu_a,
            operational_date=self.op_date,
            items=[AllocationRequestItem(self.stu_a.id, self.seat1.id, self.s1.id)],
        )

        # Stu B tries to invite Stu A to 2 more sessions (s2 + s3 -> total 3 sessions/day) -> REJECTED
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_b,
                operational_date=self.op_date,
                items=[
                    AllocationRequestItem(self.stu_b.id, self.seat2.id, self.s2.id),
                    AllocationRequestItem(self.stu_a.id, self.seat3.id, self.s2.id),
                    AllocationRequestItem(self.stu_a.id, self.seat3.id, self.s3.id),
                ],
            )

        # Stu C tries to book 3 sessions in a single group invite -> REJECTED
        with self.assertRaises(ValidationError):
            create_reservation(
                creator=self.stu_c,
                operational_date=self.op_date,
                items=[
                    AllocationRequestItem(self.stu_c.id, self.seat2.id, self.s1.id),
                    AllocationRequestItem(self.stu_c.id, self.seat2.id, self.s2.id),
                    AllocationRequestItem(self.stu_c.id, self.seat2.id, self.s3.id),
                    AllocationRequestItem(self.stu_b.id, self.seat3.id, self.s1.id),
                ],
            )

        # Dedicated sub-pages RBAC & 200 OK checks
        self.client.force_login(self.stu_a)
        self.assertEqual(self.client.get(reverse("library:my_bookings")).status_code, 200)
        self.assertEqual(self.client.get(reverse("library:operations")).status_code, 403)

        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("library:operations")).status_code, 200)
        self.assertEqual(self.client.get(reverse("library:my_bookings")).status_code, 403)

        self.client.force_login(self.supervisor)
        ops_sup = self.client.get(reverse("library:operations"))
        self.assertEqual(ops_sup.status_code, 200)
        self.assertContains(ops_sup, "Supervisor Audited Override Reservation")
