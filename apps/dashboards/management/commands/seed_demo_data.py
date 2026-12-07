from __future__ import annotations

from datetime import time, timedelta
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.accounts.models import (
    Notification,
    OperationalRole,
    SystemPolicy,
    TechnicalIncident,
    User,
    notify_user,
)
from apps.facilities.models import FacilityTicket, TicketTransition
from apps.forecasting.ml_pipeline import run_demand_forecast
from apps.forecasting.models import ForecastRun
from apps.library.models import (
    AttendeeSessionAllocation,
    BookingPolicy,
    LibrarySeat,
    LibrarySession,
    LibraryZone,
    Reservation,
    SeatClosure,
)
from apps.library.seat_catalog import sync_3d_library_seats
from apps.lost_found.models import (
    LostFoundReport,
    LostFoundTransition,
    OwnershipClaim,
    PotentialMatch,
)


DEMO_USERS = [
    ("student1", "STU-2026-001", "Alamin", OperationalRole.STUDENT),
    ("student2", "STU-2026-002", "Nadia", OperationalRole.STUDENT),
    ("student3", "STU-2026-003", "Rafiq", OperationalRole.STUDENT),
    ("libstaff", "LIB-STAFF-01", "Karim", OperationalRole.LIBRARY_STAFF),
    ("libsuper", "LIB-SUP-01", "Farhana", OperationalRole.LIBRARY_SUPERVISOR),
    ("lfreviewer", "LF-REV-01", "Tarek", OperationalRole.LF_REVIEWER),
    ("security", "SEC-OFF-01", "Major Hasan", OperationalRole.SECURITY_OFFICER),
    ("itstaff", "IT-STAFF-01", "Sajib", OperationalRole.IT_STAFF),
    ("utility", "UT-STAFF-01", "Mizan", OperationalRole.UTILITY_STAFF),
    ("manager", "MGT-OFF-01", "Dr. Rahman", OperationalRole.MANAGEMENT_OFFICER),
    ("sysadmin", "ADM-SYS-01", "Admin", OperationalRole.SYSTEM_ADMIN),
]

SESSIONS_TEMPLATE = [
    (1, "Slot 1 (08:30 AM - 10:30 AM)", time(8, 30), time(10, 30)),
    (2, "Slot 2 (10:30 AM - 12:30 PM)", time(10, 30), time(12, 30)),
    (3, "Slot 3 (12:30 PM - 02:30 PM)", time(12, 30), time(14, 30)),
    (4, "Slot 4 (02:30 PM - 04:30 PM)", time(14, 30), time(16, 30)),
]


class Command(BaseCommand):
    help = "Idempotently seeds synthetic prototype data for all 9 CampusHub operational roles and modules."

    def handle(self, *args, **options) -> None:
        users: dict[str, User] = {}
        for username, inst_id, full_name, role in DEMO_USERS:
            user, created = User.objects.get_or_create(
                username=username,
                defaults={
                    "institutional_id": inst_id,
                    "first_name": full_name,
                    "email": f"{username}@campushub.prototype.local",
                    "email_verified": True,
                    "role": role,
                    "is_staff": role == OperationalRole.SYSTEM_ADMIN,
                    "is_superuser": role == OperationalRole.SYSTEM_ADMIN,
                },
            )
            if created:
                user.set_password("CampusHub@2026")
                user.save()
            else:
                updates = []
                if not user.email_verified:
                    user.email_verified = True
                    updates.append("email_verified")
                if user.first_name != full_name:
                    user.first_name = full_name
                    updates.append("first_name")
                if updates:
                    user.save(update_fields=updates)
            users[username] = user

        BookingPolicy.get_active()
        SystemPolicy.get_active()

        # Sync exact 3D library floorplan zones (7 zones) & 318 reservable seats
        sync_3d_library_seats()

        today = timezone.localdate()
        # Seed 3 past days (for hybrid ML blending) + today + next 3 days
        for offset in range(-3, 4):
            target_date = today + timedelta(days=offset)
            for slot_order, label, start_t, end_t in SESSIONS_TEMPLATE:
                LibrarySession.objects.get_or_create(
                    session_date=target_date,
                    slot_order=slot_order,
                    defaults={"label": label, "start_time": start_t, "end_time": end_t},
                )

        # Seed sample historical & active library reservations idempotently on 3D seats
        if not Reservation.objects.filter(idempotency_key="seed-hist-res-1").exists():
            past_date = today - timedelta(days=1)
            past_sess = LibrarySession.objects.filter(
                session_date=past_date, slot_order=2
            ).first()
            carrel_seat = LibrarySeat.objects.filter(seat_code="C1-N01").first()
            if past_sess and carrel_seat:
                hist_res = Reservation.objects.create(
                    creator=users["student1"],
                    operational_date=past_date,
                    booking_type=Reservation.BookingType.INDIVIDUAL,
                    status=Reservation.Status.COMPLETED,
                    idempotency_key="seed-hist-res-1",
                )
                AttendeeSessionAllocation.objects.create(
                    reservation=hist_res,
                    attendee=users["student1"],
                    seat=carrel_seat,
                    session=past_sess,
                    status=AttendeeSessionAllocation.AllocationStatus.CHECKED_IN,
                )

        # Sample today's live 3D seat states: Your Allocation (student1), Allocated (student2), Waiting (group pending)
        today_slot1 = LibrarySession.objects.filter(session_date=today, slot_order=1).first()
        today_slot2 = LibrarySession.objects.filter(session_date=today, slot_order=2).first()
        if today_slot1 and not Reservation.objects.filter(idempotency_key="seed-today-demo-3d").exists():
            s_own = LibrarySeat.objects.filter(seat_code="C1-N03").first()
            s_occ1 = LibrarySeat.objects.filter(seat_code="H-N05").first()
            s_occ2 = LibrarySeat.objects.filter(seat_code="A-N04").first()
            if s_own:
                r_own = Reservation.objects.create(
                    creator=users["student1"],
                    operational_date=today,
                    booking_type=Reservation.BookingType.INDIVIDUAL,
                    status=Reservation.Status.CONFIRMED,
                    idempotency_key="seed-today-demo-3d",
                )
                AttendeeSessionAllocation.objects.create(
                    reservation=r_own,
                    attendee=users["student1"],
                    seat=s_own,
                    session=today_slot1,
                    status=AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
                )
            if s_occ1:
                r_occ = Reservation.objects.create(
                    creator=users["student2"],
                    operational_date=today,
                    booking_type=Reservation.BookingType.INDIVIDUAL,
                    status=Reservation.Status.CONFIRMED,
                    idempotency_key="seed-today-demo-occ1",
                )
                AttendeeSessionAllocation.objects.create(
                    reservation=r_occ,
                    attendee=users["student2"],
                    seat=s_occ1,
                    session=today_slot1,
                    status=AttendeeSessionAllocation.AllocationStatus.CONFIRMED,
                )
            if s_occ2 and today_slot2:
                r_wait = Reservation.objects.create(
                    creator=users["student3"],
                    operational_date=today,
                    booking_type=Reservation.BookingType.GROUP,
                    status=Reservation.Status.PENDING_CONSENT,
                    idempotency_key="seed-today-demo-wait1",
                    invite_expires_at=timezone.now() + timedelta(hours=3),
                )
                AttendeeSessionAllocation.objects.create(
                    reservation=r_wait,
                    attendee=users["student3"],
                    seat=s_occ2,
                    session=today_slot2,
                    consent_status=AttendeeSessionAllocation.ConsentStatus.NOT_REQUIRED,
                    status=AttendeeSessionAllocation.AllocationStatus.PENDING,
                )

        # Multi-student pending group invite on tomorrow (STU-2026-001 invites STU-2026-002 & STU-2026-003)
        if not Reservation.objects.filter(idempotency_key="seed-group-invite-multi").exists():
            tomorrow = today + timedelta(days=1)
            tom_slot2 = LibrarySession.objects.filter(
                session_date=tomorrow, slot_order=2
            ).first()
            g301 = LibrarySeat.objects.filter(seat_code="A-N01").first()
            g302 = LibrarySeat.objects.filter(seat_code="A-N02").first()
            g303 = LibrarySeat.objects.filter(seat_code="A-N03").first()
            if tom_slot2 and g301 and g302 and g303:
                grp_res = Reservation.objects.create(
                    creator=users["student1"],
                    operational_date=tomorrow,
                    booking_type=Reservation.BookingType.GROUP,
                    status=Reservation.Status.PENDING_CONSENT,
                    idempotency_key="seed-group-invite-multi",
                    invite_expires_at=timezone.now() + timedelta(hours=2),
                )
                AttendeeSessionAllocation.objects.create(
                    reservation=grp_res,
                    attendee=users["student1"],
                    seat=g301,
                    session=tom_slot2,
                    consent_status=AttendeeSessionAllocation.ConsentStatus.NOT_REQUIRED,
                    status=AttendeeSessionAllocation.AllocationStatus.PENDING,
                )
                for inv_user, inv_seat in (
                    (users["student2"], g302),
                    (users["student3"], g303),
                ):
                    AttendeeSessionAllocation.objects.create(
                        reservation=grp_res,
                        attendee=inv_user,
                        seat=inv_seat,
                        session=tom_slot2,
                        consent_status=AttendeeSessionAllocation.ConsentStatus.PENDING,
                        status=AttendeeSessionAllocation.AllocationStatus.PENDING,
                    )

        # Sample temporary seat closure today
        today_slot4 = LibrarySession.objects.filter(session_date=today, slot_order=4).first()
        closed_seat = LibrarySeat.objects.filter(seat_code="P1-N").first()
        if today_slot4 and closed_seat:
            SeatClosure.objects.get_or_create(
                seat=closed_seat,
                session=today_slot4,
                defaults={
                    "reason": "Scheduled power-socket inspection",
                    "closed_by": users["libstaff"],
                },
            )

        # Lost & Found sample cases (active pair + NEEDS_INFO + ESCALATED claim)
        if not LostFoundReport.objects.exists():
            lost = LostFoundReport.objects.create(
                reporter=users["student1"],
                report_type=LostFoundReport.ReportType.LOST,
                item_category="Electronics",
                public_summary="Black scientific calculator lost near Floor 2",
                private_details="Casio fx-991EX with scratched initials 'AA' on back cover.",
                location="Central Library Floor 2",
                status=LostFoundReport.Status.ACTIVE,
            )
            found = LostFoundReport.objects.create(
                reporter=users["student2"],
                report_type=LostFoundReport.ReportType.FOUND,
                item_category="Electronics",
                public_summary="Black scientific calculator found on study desk",
                private_details="Casio fx-991EX with scratched initials 'AA' on battery lid.",
                location="Quiet Study Zone Desk Q-202",
                status=LostFoundReport.Status.ACTIVE,
            )
            PotentialMatch.objects.create(
                lost_report=lost,
                found_report=found,
                rationale="Category and Floor 2 location match (UNVERIFIED lead — ownership proof required).",
            )
            needs_info_rep = LostFoundReport.objects.create(
                reporter=users["student3"],
                report_type=LostFoundReport.ReportType.LOST,
                item_category="Accessories",
                public_summary="Blue USB drive lost in lab",
                private_details="64GB SanDisk drive with lanyard.",
                location="Academic Building",
                status=LostFoundReport.Status.NEEDS_INFO,
                reviewer_note="Please specify which floor or computer lab room.",
            )
            LostFoundTransition.objects.create(
                report=needs_info_rep,
                from_status="SUBMITTED",
                to_status="NEEDS_INFO",
                actor=users["lfreviewer"],
                note=needs_info_rep.reviewer_note,
            )
            found_watch = LostFoundReport.objects.create(
                reporter=users["student1"],
                report_type=LostFoundReport.ReportType.FOUND,
                item_category="Accessories",
                public_summary="Silver wristwatch found near cafeteria",
                private_details="Engraved 'DIU-2024' on clasp.",
                location="Main Cafeteria Entrance",
                status=LostFoundReport.Status.ACTIVE,
            )
            esc_claim = OwnershipClaim.objects.create(
                found_report=found_watch,
                claimant=users["student3"],
                evidence_description="Silver watch lost after lunch; conflicting verbal description at desk.",
                status=OwnershipClaim.ClaimStatus.ESCALATED,
                reviewer=users["lfreviewer"],
                assigned_security_officer=users["security"],
                decision_reason="Conflicting serial/engraving statements — escalated to Security Officer.",
            )
            LostFoundTransition.objects.create(
                claim=esc_claim,
                from_status="PENDING",
                to_status="ESCALATED",
                actor=users["lfreviewer"],
                note=esc_claim.decision_reason,
            )

        # Facility & Equipment tickets
        if not FacilityTicket.objects.exists():
            t1 = FacilityTicket.objects.create(
                reporter=users["student1"],
                issue_type=FacilityTicket.IssueType.EQUIPMENT,
                category="Projector / AV",
                location="Academic Building Room 405",
                description="Classroom projector flickers and loses HDMI signal every 5 minutes.",
                priority=FacilityTicket.Priority.HIGH,
                status=FacilityTicket.Status.ASSIGNED,
                assigned_to=users["itstaff"],
            )
            TicketTransition.objects.create(
                ticket=t1,
                from_status="SUBMITTED",
                to_status="ASSIGNED",
                actor=users["manager"],
                note="Assigned to IT Staff for HDMI port inspection.",
            )
            t2 = FacilityTicket.objects.create(
                reporter=users["student2"],
                issue_type=FacilityTicket.IssueType.FACILITY,
                category="Electrical / AC",
                location="Library Floor 3 West Wing",
                description="Air conditioner unit 2 is leaking condensation near seat G-304.",
                priority=FacilityTicket.Priority.MEDIUM,
                status=FacilityTicket.Status.SUBMITTED,
            )
            TicketTransition.objects.create(
                ticket=t2,
                from_status="NEW",
                to_status="SUBMITTED",
                actor=users["student2"],
                note="Initial student submission.",
            )
            t3 = FacilityTicket.objects.create(
                reporter=users["student2"],
                issue_type=FacilityTicket.IssueType.EQUIPMENT,
                category="Wi-Fi Access Point",
                location="Central Library Floor 2",
                description="Intermittent Wi-Fi disconnects near Quiet Study Zone.",
                priority=FacilityTicket.Priority.MEDIUM,
                status=FacilityTicket.Status.NEEDS_INFO,
                assigned_to=users["itstaff"],
            )
            TicketTransition.objects.create(
                ticket=t3,
                from_status="IN_PROGRESS",
                to_status="NEEDS_INFO",
                actor=users["itstaff"],
                note="Please confirm exact desk code and approximate time of packet drop.",
            )

        if not TechnicalIncident.objects.exists():
            TechnicalIncident.objects.create(
                title="Scheduled Neon PostgreSQL connection pool check",
                affected_module="system",
                severity=TechnicalIncident.Severity.LOW,
                status=TechnicalIncident.Status.DIAGNOSING,
                diagnosis_notes="Verifying cold-start latency under free-tier idle timeout.",
                reported_by=users["itstaff"],
            )

        if not Notification.objects.exists():
            notify_user(
                recipient=users["student2"],
                module="library",
                title="Group Study Invitation Pending Consent",
                message="STU-2026-001 invited you to a group booking in Group Study Zone.",
                link_url="/library/",
            )
            notify_user(
                recipient=users["student3"],
                module="lost_found",
                title="Lost & Found Clarification Requested",
                message="Reviewer requested exact room details on your lost USB drive report.",
                link_url="/lost-found/",
            )
            notify_user(
                recipient=users["itstaff"],
                module="facilities",
                title="High-Priority Equipment Ticket Assigned",
                message="Projector / AV fault at Academic Building Room 405 awaits acceptance.",
                link_url="/facilities/",
            )
            notify_user(
                recipient=users["security"],
                module="lost_found",
                title="Escalated Ownership Claim Assigned",
                message="Disputed claim on 'Silver wristwatch found near cafeteria' requires security review.",
                link_url="/lost-found/",
            )

        if not ForecastRun.objects.exists():
            run_demand_forecast(actor=users["sysadmin"], horizon_days=3)

        self.stdout.write(
            self.style.SUCCESS(
                "CampusHub synthetic demo data seeded idempotently! All 9 role accounts ready (Password: CampusHub@2026)."
            )
        )
